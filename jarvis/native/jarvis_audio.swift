// jarvis-audio: microphone + "what the Mac is playing", for Jarvis's echo canceller.
//
// Builds a private aggregate device out of the default input device (the mic) and a Core Audio
// process tap on all system output (macOS 14.2+), so both arrive in the same IO callback, on the
// same clock. Each callback is mixed to mono, resampled to 16 kHz and written to stdout as
// interleaved float32 pairs: [mic, reference, mic, reference, ...].
//
// Status goes to stderr as one JSON object per line. Exit codes: 0 stopped, 1 setup failed,
// 3 the default input or output device changed (the caller should just start it again).
//
// Build:  swiftc -O -o jarvis-audio jarvis_audio.swift
// Usage:  jarvis-audio [--no-tap] [--seconds N] [--info]

@preconcurrency import AVFoundation
import CoreAudio
import Foundation

let outRate = 16000.0

// ------------------------------------------------------------------ helpers
func status(_ fields: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: fields),
       var line = String(data: data, encoding: .utf8) {
        line += "\n"
        FileHandle.standardError.write(line.data(using: .utf8)!)
    }
}

func fail(_ message: String, _ err: OSStatus = 0) -> Never {
    status(["event": "error", "message": message, "osstatus": Int(err)])
    exit(1)
}

func address(_ selector: AudioObjectPropertySelector,
             _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: selector, mScope: scope, mElement: kAudioObjectPropertyElementMain)
}

func getValue<T>(_ id: AudioObjectID, _ selector: AudioObjectPropertySelector, _ initial: T,
                 _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> T? {
    var addr = address(selector, scope)
    var value = initial
    var size = UInt32(MemoryLayout<T>.size)
    let err = withUnsafeMutablePointer(to: &value) { AudioObjectGetPropertyData(id, &addr, 0, nil, &size, $0) }
    return err == noErr ? value : nil
}

func getString(_ id: AudioObjectID, _ selector: AudioObjectPropertySelector) -> String? {
    var addr = address(selector)
    var value: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    let err = withUnsafeMutablePointer(to: &value) { AudioObjectGetPropertyData(id, &addr, 0, nil, &size, $0) }
    guard err == noErr, let v = value else { return nil }
    return v.takeRetainedValue() as String
}

/// Channel count of each input buffer (stream) a device delivers to an IOProc.
func inputBufferChannels(_ id: AudioObjectID) -> [Int] {
    var addr = address(kAudioDevicePropertyStreamConfiguration, kAudioObjectPropertyScopeInput)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(id, &addr, 0, nil, &size) == noErr, size > 0 else { return [] }
    let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: 16)
    defer { raw.deallocate() }
    guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, raw) == noErr else { return [] }
    let list = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self))
    return list.map { Int($0.mNumberChannels) }
}

func writeAll(_ ptr: UnsafeRawPointer, _ count: Int) {
    var done = 0
    while done < count {
        let n = write(1, ptr + done, count - done)
        if n <= 0 { exit(0) }  // Jarvis went away
        done += n
    }
}

// ------------------------------------------------------------------ arguments
var useTap = true
var stopAfter: Double = 0
var infoOnly = false
var args = CommandLine.arguments.dropFirst().makeIterator()
while let a = args.next() {
    switch a {
    case "--no-tap": useTap = false
    case "--seconds": stopAfter = Double(args.next() ?? "0") ?? 0
    case "--info": infoOnly = true
    default: fail("unknown argument \(a)")
    }
}

// ------------------------------------------------------------------ devices
let system = AudioObjectID(kAudioObjectSystemObject)
guard let micID = getValue(system, kAudioHardwarePropertyDefaultInputDevice, AudioDeviceID(0)), micID != 0 else {
    fail("No default input device (microphone).")
}
guard let micUID = getString(micID, kAudioDevicePropertyDeviceUID) else { fail("Can't read the microphone's UID.") }
let micName = getString(micID, kAudioObjectPropertyName) ?? "microphone"
let outID = getValue(system, kAudioHardwarePropertyDefaultOutputDevice, AudioDeviceID(0)) ?? 0
let outName = outID != 0 ? (getString(outID, kAudioObjectPropertyName) ?? "output") : "none"
let micChannels = inputBufferChannels(micID)

if infoOnly {
    status(["event": "info", "mic": micName, "mic_buffers": micChannels, "output": outName,
            "mic_rate": getValue(micID, kAudioDevicePropertyNominalSampleRate, Float64(0)) ?? 0,
            "output_rate": outID != 0 ? (getValue(outID, kAudioDevicePropertyNominalSampleRate, Float64(0)) ?? 0) : 0])
    exit(0)
}

// ------------------------------------------------------------------ tap + aggregate device
var tapID = AudioObjectID(kAudioObjectUnknown)
var tapUID = ""
if useTap {
    if #available(macOS 14.2, *) {
        let desc = CATapDescription(monoGlobalTapButExcludeProcesses: [])
        desc.uuid = UUID()
        desc.name = "Jarvis echo reference"
        desc.isPrivate = true
        desc.muteBehavior = .unmuted
        let err = AudioHardwareCreateProcessTap(desc, &tapID)
        if err != noErr {
            fail("Couldn't create the system audio tap. Allow Terminal under System Settings › Privacy & Security › "
                 + "Screen & System Audio Recording (System Audio Recording Only).", err)
        }
        tapUID = desc.uuid.uuidString
    } else {
        fail("Capturing system audio needs macOS 14.2 or later.")
    }
}

var aggregate: [String: Any] = [
    kAudioAggregateDeviceNameKey: "Jarvis AEC",
    kAudioAggregateDeviceUIDKey: "jarvis.aec." + UUID().uuidString,
    kAudioAggregateDeviceMainSubDeviceKey: micUID,
    kAudioAggregateDeviceIsPrivateKey: true,
    kAudioAggregateDeviceIsStackedKey: false,
    kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: micUID]],
]
if useTap {
    aggregate[kAudioAggregateDeviceTapAutoStartKey] = true
    aggregate[kAudioAggregateDeviceTapListKey] = [[kAudioSubTapUIDKey: tapUID, kAudioSubTapDriftCompensationKey: true]]
}
var aggID = AudioObjectID(kAudioObjectUnknown)
var err = AudioHardwareCreateAggregateDevice(aggregate as CFDictionary, &aggID)
if err != noErr { fail("Couldn't create the aggregate device.", err) }

func cleanup() {
    if aggID != kAudioObjectUnknown { AudioHardwareDestroyAggregateDevice(aggID) }
    if #available(macOS 14.2, *), tapID != kAudioObjectUnknown { AudioHardwareDestroyProcessTap(tapID) }
}

let rate = getValue(aggID, kAudioDevicePropertyNominalSampleRate, Float64(0)) ?? 48000
let aggChannels = inputBufferChannels(aggID)
// The aggregate lists the mic's input streams first, then the tap's.
let micBuffers = min(micChannels.count, aggChannels.count)
status(["event": "started", "mic": micName, "output": outName, "rate": rate, "tap": useTap,
        "mic_buffers": micChannels, "aggregate_buffers": aggChannels])
if useTap && aggChannels.count <= micBuffers {
    status(["event": "warning", "message": "The aggregate device shows no tap stream; the reference will be silent."])
}

// ------------------------------------------------------------------ conversion to 16 kHz
let inFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate, channels: 2, interleaved: false)!
let outFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: outRate, channels: 2, interleaved: true)!
guard let converter = AVAudioConverter(from: inFormat, to: outFormat) else { fail("Can't make a sample rate converter.") }
let work = DispatchQueue(label: "jarvis.audio.convert")
var refPeak: Float = 0
var refZeroSince = Date()
var warnedSilent = false

func convertAndWrite(mic: [Float], ref: [Float]) {
    let n = mic.count
    guard n > 0, let inBuf = AVAudioPCMBuffer(pcmFormat: inFormat, frameCapacity: AVAudioFrameCount(n)) else { return }
    inBuf.frameLength = AVAudioFrameCount(n)
    mic.withUnsafeBufferPointer { inBuf.floatChannelData![0].update(from: $0.baseAddress!, count: n) }
    ref.withUnsafeBufferPointer { inBuf.floatChannelData![1].update(from: $0.baseAddress!, count: n) }
    let capacity = AVAudioFrameCount(Double(n) * outRate / rate) + 64
    guard let outBuf = AVAudioPCMBuffer(pcmFormat: outFormat, frameCapacity: capacity) else { return }
    var fed = false
    var convError: NSError?
    converter.convert(to: outBuf, error: &convError) { _, inputStatus in
        if fed { inputStatus.pointee = .noDataNow; return nil }
        fed = true
        inputStatus.pointee = .haveData
        return inBuf
    }
    let abl = outBuf.audioBufferList.pointee.mBuffers
    if outBuf.frameLength > 0, let data = abl.mData {
        writeAll(data, Int(outBuf.frameLength) * 2 * MemoryLayout<Float>.size)
    }
}

// ------------------------------------------------------------------ IO
var procID: AudioDeviceIOProcID?
let ioQueue = DispatchQueue(label: "jarvis.audio.io", qos: .userInteractive)
err = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, ioQueue) { _, inputData, _, _, _ in
    let buffers = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inputData))
    guard buffers.count > 0 else { return }
    var frames = 0
    for b in buffers where b.mNumberChannels > 0 {
        frames = max(frames, Int(b.mDataByteSize) / (MemoryLayout<Float>.size * Int(b.mNumberChannels)))
    }
    guard frames > 0 else { return }
    var mic = [Float](repeating: 0, count: frames)
    var ref = [Float](repeating: 0, count: frames)
    func mix(_ range: Range<Int>, into out: inout [Float]) {
        var total = 0
        for i in range where i < buffers.count {
            let b = buffers[i]
            let ch = Int(b.mNumberChannels)
            guard ch > 0, let p = b.mData?.assumingMemoryBound(to: Float.self) else { continue }
            let n = min(frames, Int(b.mDataByteSize) / (MemoryLayout<Float>.size * ch))
            for f in 0..<n { for c in 0..<ch { out[f] += p[f * ch + c] } }
            total += ch
        }
        if total > 1 { let s = 1 / Float(total); for f in 0..<frames { out[f] *= s } }
    }
    mix(0..<micBuffers, into: &mic)
    mix(micBuffers..<buffers.count, into: &ref)
    work.async {
        // If the Mac is playing something but the tap is exactly silent, permission is probably missing.
        let peak = ref.reduce(0) { max($0, abs($1)) }
        if peak > 0 { refZeroSince = Date(); refPeak = max(refPeak, peak) }
        if useTap && !warnedSilent && Date().timeIntervalSince(refZeroSince) > 5 && outID != 0,
           let running = getValue(outID, kAudioDevicePropertyDeviceIsRunningSomewhere, UInt32(0)), running != 0 {
            warnedSilent = true
            status(["event": "warning", "message": "Audio is playing but the system audio tap is silent. Allow Terminal under "
                    + "System Settings › Privacy & Security › Screen & System Audio Recording (System Audio Recording Only)."])
        }
        convertAndWrite(mic: mic, ref: ref)
    }
}
if err != noErr { cleanup(); fail("Couldn't attach to the aggregate device.", err) }
err = AudioDeviceStart(aggID, procID)
if err != noErr { cleanup(); fail("Couldn't start audio capture (is microphone access allowed for Terminal?).", err) }

// ------------------------------------------------------------------ lifecycle
func stop(_ code: Int32, _ why: String) -> Never {
    AudioDeviceStop(aggID, procID)
    if let p = procID { AudioDeviceDestroyIOProcID(aggID, p) }
    cleanup()
    status(["event": "stopped", "reason": why])
    exit(code)
}

signal(SIGTERM, SIG_IGN)
signal(SIGINT, SIG_IGN)
let sigterm = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
sigterm.setEventHandler { stop(0, "terminated") }
sigterm.resume()
let sigint = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
sigint.setEventHandler { stop(0, "interrupted") }
sigint.resume()

for selector in [kAudioHardwarePropertyDefaultInputDevice, kAudioHardwarePropertyDefaultOutputDevice] {
    var addr = address(selector)
    AudioObjectAddPropertyListenerBlock(system, &addr, DispatchQueue.main) { _, _ in
        stop(3, "default device changed")
    }
}

// Quit when Jarvis closes our stdin (so we never outlive it).
Thread.detachNewThread {
    var byte: UInt8 = 0
    while read(0, &byte, 1) > 0 {}
    DispatchQueue.main.async { stop(0, "stdin closed") }
}

if stopAfter > 0 {
    DispatchQueue.main.asyncAfter(deadline: .now() + stopAfter) { stop(0, "time limit") }
}
dispatchMain()
