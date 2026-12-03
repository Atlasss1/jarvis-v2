// jarvis-screen: the hands and the "what's under the cursor" half of Jarvis's screen control.
//
// Deliberately dumb: it does exactly one thing per run and prints one JSON object. Every decision
// (what may be clicked, what may be typed, whether the user approved it) is made in Python, in
// jarvis/tools/screen.py, where it's tested. Coordinates are global screen points with the origin
// at the top-left of the main display, the same space CGEvent uses.
//
// Build:  swiftc -O -o jarvis-screen jarvis_screen.swift   (jarvis/native/__init__.py does this on first use)
// Usage:
//   jarvis-screen status                  permissions, frontmost app and window, display size, cursor
//   jarvis-screen request                 ask macOS for Accessibility and Screen Recording (shows the prompts)
//   jarvis-screen element X Y             the UI element at a point, with its parents (role, title, ...)
//   jarvis-screen focused                 the UI element that has keyboard focus
//   jarvis-screen move X Y
//   jarvis-screen click X Y [left|right] [COUNT]
//   jarvis-screen scroll X Y DY [DX]      DY > 0 scrolls the content down (like dragging the scrollbar down)
//   jarvis-screen type                    types the UTF-8 text read from stdin (never from argv, so it
//                                         doesn't show up in `ps`)
//   jarvis-screen key KEYCODE FLAGS       one key press with modifier flags (CGEventFlags raw value)
//   jarvis-screen activate PID [TITLE]    bring an app (and its window with that title) back to the front,
//                                         e.g. after the user answered an approval in Terminal or the HUD
//   jarvis-screen overlay [TEXT]          red border + label on every display until stdin closes; each
//                                         line read from stdin replaces the label text
//
// Exit codes: 0 ok, 1 bad usage or failure (JSON has "error"), 2 Accessibility not granted.

import ApplicationServices
import Cocoa
import CoreGraphics
import Foundation

// ------------------------------------------------------------------ output
func emit(_ obj: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
       let s = String(data: data, encoding: .utf8) {
        print(s)
    }
}

func fail(_ message: String, code: Int32 = 1) -> Never {
    emit(["ok": false, "error": message])
    exit(code)
}

func needAccessibility() {
    if !AXIsProcessTrusted() {
        fail("Accessibility permission isn't granted, so macOS would ignore synthetic clicks and keys.", code: 2)
    }
}

func num(_ s: String) -> Double {
    guard let v = Double(s), v.isFinite else { fail("not a number: \(s)") }
    return v
}

// ------------------------------------------------------------------ accessibility (reading)
func attr(_ el: AXUIElement, _ name: String) -> AnyObject? {
    var value: AnyObject?
    let err = AXUIElementCopyAttributeValue(el, name as CFString, &value)
    return err == .success ? value : nil
}

func str(_ el: AXUIElement, _ name: String, limit: Int = 200) -> String {
    guard let v = attr(el, name) else { return "" }
    if let s = v as? String { return String(s.prefix(limit)) }
    if let n = v as? NSNumber { return n.stringValue }
    return ""
}

func describe(_ el: AXUIElement, depth: Int = 0) -> [String: Any] {
    var pid: pid_t = 0
    AXUIElementGetPid(el, &pid)
    let role = str(el, kAXRoleAttribute)
    let subrole = str(el, kAXSubroleAttribute)
    let secure = subrole == "AXSecureTextField" || role == "AXSecureTextField"
    var settable: DarwinBoolean = false
    AXUIElementIsAttributeSettable(el, kAXValueAttribute as CFString, &settable)
    var d: [String: Any] = [
        "role": role,
        "subrole": subrole,
        "role_description": str(el, kAXRoleDescriptionAttribute),
        "title": str(el, kAXTitleAttribute),
        "description": str(el, kAXDescriptionAttribute),
        "help": str(el, kAXHelpAttribute),
        "placeholder": str(el, "AXPlaceholderValue"),
        "identifier": str(el, kAXIdentifierAttribute),
        "secure": secure,
        "editable": settable.boolValue,
        "pid": Int(pid),
    ]
    // Never read the value of a password field; for others, a short value helps (button labels, links).
    d["value"] = secure ? "" : str(el, kAXValueAttribute, limit: 120)
    if let titleEl = attr(el, kAXTitleUIElementAttribute), CFGetTypeID(titleEl) == AXUIElementGetTypeID() {
        d["label"] = str(titleEl as! AXUIElement, kAXValueAttribute, limit: 120)
    }
    return d
}

/// The element and up to `levels` of its parents: the text you click is often a static text inside a button.
func chain(_ el: AXUIElement, levels: Int = 4) -> [[String: Any]] {
    var out = [describe(el)]
    var cur = el
    for _ in 0..<levels {
        guard let p = attr(cur, kAXParentAttribute), CFGetTypeID(p) == AXUIElementGetTypeID() else { break }
        cur = p as! AXUIElement
        let d = describe(cur)
        if (d["role"] as? String) == "AXApplication" || (d["role"] as? String) == "AXWindow" { break }
        out.append(d)
    }
    return out
}

/// Chrome and Electron apps only build their accessibility tree when asked; this asks. Harmless elsewhere.
func wakeAccessibility(pid: pid_t) {
    let app = AXUIElementCreateApplication(pid)
    AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue)
}

func frontmost() -> [String: Any] {
    guard let app = NSWorkspace.shared.frontmostApplication else { return [:] }
    var d: [String: Any] = [
        "name": app.localizedName ?? "",
        "bundle": app.bundleIdentifier ?? "",
        "pid": Int(app.processIdentifier),
    ]
    if AXIsProcessTrusted() {
        let axApp = AXUIElementCreateApplication(app.processIdentifier)
        if let w = attr(axApp, kAXFocusedWindowAttribute), CFGetTypeID(w) == AXUIElementGetTypeID() {
            d["window"] = str(w as! AXUIElement, kAXTitleAttribute)
        }
    }
    return d
}

func cursor() -> CGPoint {
    CGEvent(source: nil)?.location ?? .zero
}

func status() -> [String: Any] {
    let id = CGMainDisplayID()
    let b = CGDisplayBounds(id)
    var pixelsWide = Int(b.width)
    if let mode = CGDisplayCopyDisplayMode(id) { pixelsWide = mode.pixelWidth }
    let c = cursor()
    return [
        "ok": true,
        "accessibility": AXIsProcessTrusted(),
        "screen_recording": CGPreflightScreenCaptureAccess(),
        "frontmost": frontmost(),
        "display": ["width": Double(b.width), "height": Double(b.height),
                    "scale": b.width > 0 ? Double(pixelsWide) / Double(b.width) : 1.0,
                    "count": NSScreen.screens.count],
        "cursor": ["x": Double(c.x), "y": Double(c.y)],
    ]
}

// ------------------------------------------------------------------ events (acting)
let source = CGEventSource(stateID: .hidSystemState)

func post(_ e: CGEvent?) {
    guard let e = e else { fail("couldn't create the event") }
    e.post(tap: .cghidEventTap)
}

func move(_ p: CGPoint) {
    post(CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: p, mouseButton: .left))
    usleep(40_000)
}

func click(_ p: CGPoint, right: Bool, count: Int) {
    move(p)
    let (down, up, button): (CGEventType, CGEventType, CGMouseButton) =
        right ? (.rightMouseDown, .rightMouseUp, .right) : (.leftMouseDown, .leftMouseUp, .left)
    for i in 1...max(1, min(count, 3)) {
        for type in [down, up] {
            let e = CGEvent(mouseEventSource: source, mouseType: type, mouseCursorPosition: p, mouseButton: button)
            e?.setIntegerValueField(.mouseEventClickState, value: Int64(i))
            post(e)
            usleep(25_000)
        }
        usleep(60_000)
    }
}

func scroll(_ p: CGPoint, dy: Int32, dx: Int32) {
    move(p)
    // Wheel deltas are "content moves this way": negative wheel1 scrolls the page down.
    post(CGEvent(scrollWheelEvent2Source: source, units: .pixel, wheelCount: 2, wheel1: -dy, wheel2: -dx, wheel3: 0))
}

func typeText(_ text: String) {
    for ch in text {
        let units = Array(String(ch).utf16)
        for down in [true, false] {
            let e = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: down)
            e?.flags = []
            e?.keyboardSetUnicodeString(stringLength: units.count, unicodeString: units)
            post(e)
        }
        usleep(12_000)
    }
}

func key(_ code: CGKeyCode, flags: UInt64) {
    for down in [true, false] {
        let e = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: down)
        e?.flags = CGEventFlags(rawValue: flags)
        post(e)
        usleep(20_000)
    }
}

// ------------------------------------------------------------------ overlay (the visible "I'm in control" sign)
// Thin red strips along each display's edges plus a small banner at the bottom, each its own window, rather
// than one full-screen window: that way the accessibility hit test under a click point still finds the real
// app, not the overlay. All of them ignore the mouse, so clicks go straight through.
final class Overlay: NSObject, NSApplicationDelegate {
    var windows: [NSWindow] = []
    var labels: [NSTextField] = []
    let initial: String
    let red = NSColor(calibratedRed: 0.9, green: 0.13, blue: 0.11, alpha: 0.9)

    init(text: String) { initial = text }

    func makeWindow(_ rect: NSRect) -> NSWindow {
        let w = NSWindow(contentRect: rect, styleMask: .borderless, backing: .buffered, defer: false)
        w.level = .screenSaver
        w.isOpaque = false
        w.backgroundColor = red
        w.hasShadow = false
        w.ignoresMouseEvents = true          // clicks go straight through to the app underneath
        w.sharingType = .none                // keep it out of Jarvis's own screenshots where macOS allows
        w.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle, .fullScreenAuxiliary]
        w.orderFrontRegardless()             // shows without taking focus from the app being driven
        windows.append(w)
        return w
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        let t: CGFloat = 5
        for screen in NSScreen.screens {
            let f = screen.frame
            _ = makeWindow(NSRect(x: f.minX, y: f.maxY - t, width: f.width, height: t))   // top
            _ = makeWindow(NSRect(x: f.minX, y: f.minY, width: f.width, height: t))       // bottom
            _ = makeWindow(NSRect(x: f.minX, y: f.minY, width: t, height: f.height))      // left
            _ = makeWindow(NSRect(x: f.maxX - t, y: f.minY, width: t, height: f.height))  // right
            let width = min(760, f.width - 40)
            let banner = makeWindow(NSRect(x: f.minX + (f.width - width) / 2, y: f.minY + t + 6, width: width, height: 24))
            let label = NSTextField(labelWithString: initial)
            label.font = NSFont.boldSystemFont(ofSize: 13)
            label.textColor = .white
            label.alignment = .center
            label.lineBreakMode = .byTruncatingTail
            label.frame = NSRect(x: 8, y: 3, width: width - 16, height: 18)
            banner.contentView?.addSubview(label)
            labels.append(label)
        }
        Thread.detachNewThread {
            while let line = readLine(strippingNewline: true) {
                DispatchQueue.main.async { self.labels.forEach { $0.stringValue = line } }
            }
            exit(0)                              // stdin closed: Jarvis is done (or gone), so the sign goes too
        }
    }
}

// ------------------------------------------------------------------ main
var args = Array(CommandLine.arguments.dropFirst())
let cmd = args.isEmpty ? "status" : args.removeFirst()

switch cmd {
case "status":
    emit(status())
case "request":
    let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
    _ = AXIsProcessTrustedWithOptions(opts)
    if !CGPreflightScreenCaptureAccess() { _ = CGRequestScreenCaptureAccess() }
    emit(status())
case "element":
    guard args.count >= 2 else { fail("usage: element X Y") }
    needAccessibility()
    if let front = NSWorkspace.shared.frontmostApplication { wakeAccessibility(pid: front.processIdentifier) }
    var el: AXUIElement?
    let err = AXUIElementCopyElementAtPosition(AXUIElementCreateSystemWide(), Float(num(args[0])), Float(num(args[1])), &el)
    guard err == .success, let found = el else { emit(["ok": true, "chain": []]); exit(0) }
    emit(["ok": true, "chain": chain(found)])
case "focused":
    needAccessibility()
    guard let front = NSWorkspace.shared.frontmostApplication else { emit(["ok": true, "chain": []]); exit(0) }
    wakeAccessibility(pid: front.processIdentifier)
    let app = AXUIElementCreateApplication(front.processIdentifier)
    guard let f = attr(app, kAXFocusedUIElementAttribute), CFGetTypeID(f) == AXUIElementGetTypeID() else {
        emit(["ok": true, "chain": []]); exit(0)
    }
    emit(["ok": true, "chain": chain(f as! AXUIElement, levels: 2)])
case "move":
    guard args.count >= 2 else { fail("usage: move X Y") }
    needAccessibility()
    move(CGPoint(x: num(args[0]), y: num(args[1])))
    emit(["ok": true])
case "click":
    guard args.count >= 2 else { fail("usage: click X Y [left|right] [COUNT]") }
    needAccessibility()
    let right = args.count > 2 && args[2] == "right"
    let count = args.count > 3 ? Int(num(args[3])) : 1
    click(CGPoint(x: num(args[0]), y: num(args[1])), right: right, count: count)
    emit(["ok": true])
case "scroll":
    guard args.count >= 3 else { fail("usage: scroll X Y DY [DX]") }
    needAccessibility()
    let dx = args.count > 3 ? Int32(num(args[3])) : 0
    scroll(CGPoint(x: num(args[0]), y: num(args[1])), dy: Int32(num(args[2])), dx: dx)
    emit(["ok": true])
case "type":
    needAccessibility()
    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard let text = String(data: data, encoding: .utf8) else { fail("stdin wasn't UTF-8") }
    typeText(text)
    emit(["ok": true, "chars": text.count])
case "key":
    guard args.count >= 2, let code = UInt16(args[0]), let flags = UInt64(args[1]) else { fail("usage: key KEYCODE FLAGS") }
    needAccessibility()
    key(CGKeyCode(code), flags: flags)
    emit(["ok": true])
case "activate":
    guard args.count >= 1, let pid = Int32(args[0]) else { fail("usage: activate PID [WINDOW TITLE]") }
    needAccessibility()
    let axApp = AXUIElementCreateApplication(pid)
    if args.count > 1 {
        let title = args[1...].joined(separator: " ")
        if let wins = attr(axApp, kAXWindowsAttribute) as? [AXUIElement] {
            for w in wins where str(w, kAXTitleAttribute, limit: 2000) == title {
                AXUIElementSetAttributeValue(w, kAXMainAttribute as CFString, kCFBooleanTrue)
                AXUIElementPerformAction(w, kAXRaiseAction as CFString)
                break
            }
        }
    }
    // The accessibility way first (works from a background tool), then the AppKit way as a fallback.
    AXUIElementSetAttributeValue(axApp, kAXFrontmostAttribute as CFString, kCFBooleanTrue)
    if NSWorkspace.shared.frontmostApplication?.processIdentifier != pid {
        NSRunningApplication(processIdentifier: pid)?.activate(options: [])
    }
    usleep(350_000)
    emit(["ok": true, "frontmost": frontmost()])
case "overlay":
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)          // no Dock icon, never becomes the frontmost app
    let delegate = Overlay(text: args.first ?? "JARVIS is controlling the screen")
    app.delegate = delegate
    app.run()
default:
    fail("unknown command: \(cmd)")
}
