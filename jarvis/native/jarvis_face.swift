// jarvis-face: find faces in one picture with Apple's Vision framework and describe each one as numbers.
//
// Deliberately dumb, like jarvis-screen: one picture in, one JSON object out. Every decision (who it is,
// whether that's enough to answer) is made in Python, in jarvis/identity/face.py, where it's tested.
// Pictures come in on stdin (from the webcam, in memory) or as a file path (enrollment photos). This
// program never writes a picture anywhere.
//
// Build:  swiftc -O -o jarvis-face jarvis_face.swift   (jarvis/native/__init__.py does this on first use)
// Usage:
//   jarvis-face analyze -        JPEG/PNG bytes on stdin
//   jarvis-face analyze PATH     a photo file (HEIC, JPEG, PNG)
// Output: {"width":W,"height":H,"faces":[{"box":[x,y,w,h] (0..1, top-left origin),"confidence":c,
//          "roll":r,"yaw":y,"print":[floats] (Vision feature print of the aligned face crop)}]}
//
// The "print" is VNGenerateImageFeaturePrintRequest run on a square crop around the face, rotated so the
// eyes are level. It is a general-purpose image descriptor, not a trained face-identity model, so it is a
// fallback; face.py prefers an ONNX face-recognition model when one is installed (see docs/GUIDE.md).

import CoreImage
import CoreML
import Foundation
import Vision

func emit(_ obj: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
       let s = String(data: data, encoding: .utf8) {
        print(s)
    }
}

func fail(_ message: String) -> Never {
    emit(["error": message])
    exit(1)
}

let args = CommandLine.arguments
guard args.count >= 3, args[1] == "analyze" else { fail("usage: jarvis-face analyze -|PATH") }

let data: Data
if args[2] == "-" {
    data = FileHandle.standardInput.readDataToEndOfFile()
} else {
    guard let d = FileManager.default.contents(atPath: args[2]) else { fail("can't read \(args[2])") }
    data = d
}
guard var image = CIImage(data: data, options: [.applyOrientationProperty: true]) else { fail("not a picture") }
image = image.transformed(by: CGAffineTransform(translationX: -image.extent.origin.x, y: -image.extent.origin.y))
let W = image.extent.width, H = image.extent.height
let context = CIContext(options: [.useSoftwareRenderer: false])

// JARVIS_FACE_CPU=1 forces the CPU (some sandboxes can't reach the Neural Engine / GPU).
let cpuOnly = ProcessInfo.processInfo.environment["JARVIS_FACE_CPU"] == "1"
func onCPU(_ r: VNRequest) {
    guard cpuOnly else { return }
    if #available(macOS 14.0, *), let cpu = MLComputeDevice.allComputeDevices.first(where: {
        if case .cpu = $0 { return true } else { return false } }) {
        r.setComputeDevice(cpu, for: .main)
    }
}
let detect = VNDetectFaceLandmarksRequest()
onCPU(detect)
do {
    try VNImageRequestHandler(ciImage: image, options: [:]).perform([detect])
} catch {
    fail("face detection failed: \(error)")
}

var faces: [[String: Any]] = []
for obs in (detect.results ?? []).prefix(4) {
    let b = obs.boundingBox  // normalized, bottom-left origin
    var face: [String: Any] = [
        "box": [b.minX, 1 - b.maxY, b.width, b.height].map { Double($0) },
        "confidence": Double(obs.confidence),
        "roll": Double(truncating: obs.roll ?? 0),
        "yaw": Double(truncating: obs.yaw ?? 0),
    ]
    // Square crop around the face with some margin, rotated so the eyes are level, scaled to 224 px.
    let cx = b.midX * W, cy = b.midY * H
    let side = max(b.width * W, b.height * H) * 1.25
    let roll = CGFloat(truncating: obs.roll ?? 0)
    var t = CGAffineTransform(translationX: -cx, y: -cy)
    t = t.concatenating(CGAffineTransform(rotationAngle: roll))  // undo the head tilt
    t = t.concatenating(CGAffineTransform(scaleX: 224 / side, y: 224 / side))
    t = t.concatenating(CGAffineTransform(translationX: 112, y: 112))
    let crop = image.transformed(by: t).cropped(to: CGRect(x: 0, y: 0, width: 224, height: 224))
    if let cg = context.createCGImage(crop, from: CGRect(x: 0, y: 0, width: 224, height: 224)) {
        let fp = VNGenerateImageFeaturePrintRequest()
        onCPU(fp)
        if (try? VNImageRequestHandler(cgImage: cg, options: [:]).perform([fp])) != nil,
           let o = fp.results?.first as? VNFeaturePrintObservation, o.elementType == .float {
            let n = o.elementCount
            let vec: [Float] = o.data.withUnsafeBytes { Array($0.bindMemory(to: Float.self).prefix(n)) }
            face["print"] = vec.map { Double($0) }
        }
        // 112x112 RGB for an optional ONNX face-recognition model (SFace / ArcFace), base64, memory only.
        let small = CIImage(cgImage: cg).transformed(by: CGAffineTransform(scaleX: 0.5, y: 0.5))
        var px = [UInt8](repeating: 0, count: 112 * 112 * 4)
        context.render(small, toBitmap: &px, rowBytes: 112 * 4, bounds: CGRect(x: 0, y: 0, width: 112, height: 112),
                       format: .RGBA8, colorSpace: CGColorSpaceCreateDeviceRGB())
        face["rgba112"] = Data(px).base64EncodedString()
    }
    faces.append(face)
}
emit(["width": Double(W), "height": Double(H), "faces": faces])
