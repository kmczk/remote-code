// mac-control — Remote Code の Mac タブから届いたキー・マウス操作を、この Mac に CGEvent で注入する常駐プロセス。
// サーバの builtin/mactab.py が Unix ソケット経由で使う。システム設定には「Remote Code 操作」と出る。
// 許可（アクセシビリティ）の要る操作は全部ここでする。サーバ本体には許可を持たせない（配る Mac で、許可の一覧に
// python などの名前を出さないため。工程表 4-11）。
//
// 使い方: mac-control <ソケットのパス>
//   1行1 JSON を受け取り、1行1 JSON で返す。
//   {"t":"status"}                                   → {"ok":true,"trusted":true|false,"pid":n}
//   {"t":"prompt"}                                   → アクセシビリティ許可のシステムダイアログを出す
//   {"t":"key","vk":0,"down":true,"mods":{"shift":false,"ctrl":false,"alt":false,"meta":false,"fn":false}}
//   {"t":"text","s":"こんにちは"}                     → 文字列をそのまま入力（IME を通さない Unicode 入力）
//   {"t":"move","dx":3.5,"dy":-1.0}                  → カーソルを相対移動（ドラッグ中なら leftMouseDragged）
//   {"t":"click","button":"left"|"right","count":1}  → クリック
//   {"t":"drag","on":true|false}                     → 左ボタンを押しっぱなし／離す
//   {"t":"scroll","dx":0,"dy":-12}                   → 2本指スクロール（ピクセル単位）
//   {"t":"media","k":0}                           → メディアキー（NX_KEYTYPE。0 音量↑ 1 音量↓ 7 消音 2 明るさ↑ 3 明るさ↓ 16 再生 17 次 18 前）
//   {"t":"syskey","vk":126,"mods":{"ctrl":true}}   → OS のショートカット（Mission Control・デスクトップの切り替え）。CGEvent では
//                                                     効かないので System Events の key code で押す（osascript を子で起こす。返事は待たない）
//   {"t":"focus"}                                  → 最前面のアプリの焦点の部品 {"role","subrole","x","y","w","h"}
//   {"t":"hot","pts":[[x,y],…],"roles":[…],"subs":[…]} → 点を順に見て、押せる部品（roles か subs に当たる）が最初にある
//                                                     点の番号 hit（無ければ -1）と、1 つ目の点の部品 r0
//   status の返りの caps に、使える命令（media・syskey・focus・hot）を書く。古いヘルパーには caps が無い
//
// 必要な許可: システム設定 → プライバシーとセキュリティ → アクセシビリティ にこのバイナリを追加。
// 許可が無いとキー・マウスの注入は黙って捨てられる（status の trusted で分かる）。
// dialogwatch と同じく独立した launchd ジョブにしてあるのは、許可がこのバイナリ自身に付くようにするため。

import Foundation
import ApplicationServices
import CoreGraphics
import AppKit

let args = CommandLine.arguments
guard args.count > 1 else { print("usage: mac-control <socket path>"); exit(2) }
let sockPath = args[1]

let iso: ISO8601DateFormatter = { let f = ISO8601DateFormatter(); f.timeZone = TimeZone.current; return f }()
func log(_ s: String) { print("\(iso.string(from: Date())) \(s)"); fflush(stdout) }

// ---------- 注入 ----------
var dragging = false
let src = CGEventSource(stateID: .hidSystemState)

func flags(from m: [String: Any]?) -> CGEventFlags {
    var f = CGEventFlags()
    guard let m = m else { return f }
    if m["shift"] as? Bool == true { f.insert(.maskShift) }
    if m["ctrl"] as? Bool == true { f.insert(.maskControl) }
    if m["alt"] as? Bool == true { f.insert(.maskAlternate) }
    if m["meta"] as? Bool == true { f.insert(.maskCommand) }
    if m["fn"] as? Bool == true { f.insert(.maskSecondaryFn) }
    return f
}

func postKey(vk: Int, down: Bool, mods: [String: Any]?) {
    guard let e = CGEvent(keyboardEventSource: src, virtualKey: CGKeyCode(vk), keyDown: down) else { return }
    e.flags = flags(from: mods)
    e.post(tap: .cghidEventTap)
}

func postText(_ s: String) {
    // 20 文字ずつ、keyDown に Unicode 文字列を載せて送る（IME を介さずそのまま入る）
    var chunk: [UniChar] = []
    func flush() {
        guard !chunk.isEmpty else { return }
        if let d = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true),
           let u = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false) {
            d.keyboardSetUnicodeString(stringLength: chunk.count, unicodeString: chunk)
            u.keyboardSetUnicodeString(stringLength: chunk.count, unicodeString: chunk)
            d.post(tap: .cghidEventTap); u.post(tap: .cghidEventTap)
        }
        chunk.removeAll()
    }
    for u in s.utf16 { chunk.append(u); if chunk.count >= 20 { flush() } }
    flush()
}

func cursor() -> CGPoint { return CGEvent(source: nil)?.location ?? CGPoint(x: 0, y: 0) }

func screenUnion() -> CGRect {
    var ids = [CGDirectDisplayID](repeating: 0, count: 16); var n: UInt32 = 0
    CGGetActiveDisplayList(16, &ids, &n)
    var r = CGRect.null
    for i in 0..<Int(n) { r = r.union(CGDisplayBounds(ids[i])) }
    return r.isNull ? CGDisplayBounds(CGMainDisplayID()) : r
}

func postMove(dx: Double, dy: Double) {
    let b = screenUnion(); var p = cursor()
    p.x = min(max(p.x + dx, b.minX), b.maxX - 1); p.y = min(max(p.y + dy, b.minY), b.maxY - 1)
    let type: CGEventType = dragging ? .leftMouseDragged : .mouseMoved
    guard let e = CGEvent(mouseEventSource: src, mouseType: type, mouseCursorPosition: p, mouseButton: .left) else { return }
    e.post(tap: .cghidEventTap)
}

func postClick(button: String, count: Int) {
    let p = cursor()
    let (dn, up, btn): (CGEventType, CGEventType, CGMouseButton) = button == "right" ? (.rightMouseDown, .rightMouseUp, .right) : (.leftMouseDown, .leftMouseUp, .left)
    for i in 1...max(1, count) {
        guard let d = CGEvent(mouseEventSource: src, mouseType: dn, mouseCursorPosition: p, mouseButton: btn),
              let u = CGEvent(mouseEventSource: src, mouseType: up, mouseCursorPosition: p, mouseButton: btn) else { return }
        d.setIntegerValueField(.mouseEventClickState, value: Int64(i)); u.setIntegerValueField(.mouseEventClickState, value: Int64(i))
        d.post(tap: .cghidEventTap); u.post(tap: .cghidEventTap)
    }
}

func setDrag(_ on: Bool) {
    let p = cursor()
    let t: CGEventType = on ? .leftMouseDown : .leftMouseUp
    if let e = CGEvent(mouseEventSource: src, mouseType: t, mouseCursorPosition: p, mouseButton: .left) { e.post(tap: .cghidEventTap) }
    dragging = on
}

func postScroll(dx: Double, dy: Double) {
    guard let e = CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 2, wheel1: Int32(dy.rounded()), wheel2: Int32(dx.rounded()), wheel3: 0) else { return }
    e.post(tap: .cghidEventTap)
}

// ---------- メディアキー（実物のキーと同じ systemDefined の出来事。押す→50ms→離す） ----------
let mediaQueue = DispatchQueue(label: "media")
func postMedia(_ k: Int32) {
    mediaQueue.async {
        for down in [true, false] {
            let fl: UInt = down ? 0xa00 : 0xb00
            let data1 = Int((k << 16) | Int32(fl))
            let ev = NSEvent.otherEvent(with: .systemDefined, location: .zero, modifierFlags: NSEvent.ModifierFlags(rawValue: fl),
                                        timestamp: 0, windowNumber: 0, context: nil, subtype: 8, data1: data1, data2: -1)
            ev?.cgEvent?.post(tap: .cghidEventTap)
            usleep(down ? 50_000 : 0)
        }
    }
}

// ---------- OS のショートカット（System Events の key code。osascript を子で起こし、返事は待たない） ----------
func postSysKey(vk: Int, mods: [String: Any]?) {
    var using: [String] = []
    if mods?["ctrl"] as? Bool == true { using.append("control down") }
    if mods?["alt"] as? Bool == true { using.append("option down") }
    if mods?["shift"] as? Bool == true { using.append("shift down") }
    if mods?["meta"] as? Bool == true { using.append("command down") }
    var script = "tell application \"System Events\" to key code \(vk)"
    if !using.isEmpty { script += " using {\(using.joined(separator: ", "))}" }
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
    p.arguments = ["-e", script]
    let err = Pipe(); p.standardError = err; p.standardOutput = FileHandle.nullDevice
    p.terminationHandler = { q in
        let e = String(data: err.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
        log("syskey vk=\(vk) rc=\(q.terminationStatus) \(e.prefix(160).replacingOccurrences(of: "\n", with: " "))")
    }
    // 先に返す修飾キーの離しが届いてから押す
    DispatchQueue.global().asyncAfter(deadline: .now() + 0.06) { try? p.run() }
}

// ---------- アクセシビリティで部品を読む ----------
let axSystem = AXUIElementCreateSystemWide()
func axString(_ el: AXUIElement, _ key: String) -> String? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, key as CFString, &v) == .success else { return nil }
    return v as? String
}
func axPoint(_ el: AXUIElement, _ key: String) -> CGPoint? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, key as CFString, &v) == .success, let v = v, CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
    var p = CGPoint.zero
    return AXValueGetValue(v as! AXValue, .cgPoint, &p) ? p : nil
}
func axSize(_ el: AXUIElement, _ key: String) -> CGSize? {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, key as CFString, &v) == .success, let v = v, CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
    var s = CGSize.zero
    return AXValueGetValue(v as! AXValue, .cgSize, &s) ? s : nil
}
func roleAt(_ x: Double, _ y: Double) -> [String]? {
    var el: AXUIElement?
    guard AXUIElementCopyElementAtPosition(axSystem, Float(x), Float(y), &el) == .success, let el = el else { return nil }
    return [axString(el, kAXRoleAttribute) ?? "", axString(el, kAXSubroleAttribute) ?? ""]
}
func focused() -> [String: Any] {
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(axSystem, kAXFocusedUIElementAttribute as CFString, &v) == .success, let v = v,
          CFGetTypeID(v) == AXUIElementGetTypeID() else { return ["ok": true, "role": ""] }
    let el = v as! AXUIElement
    var out: [String: Any] = ["ok": true, "role": axString(el, kAXRoleAttribute) ?? "", "subrole": axString(el, kAXSubroleAttribute) ?? ""]
    if let p = axPoint(el, kAXPositionAttribute), let s = axSize(el, kAXSizeAttribute) {
        out["x"] = Double(p.x); out["y"] = Double(p.y); out["w"] = Double(s.width); out["h"] = Double(s.height)
    }
    return out
}
func hot(_ j: [String: Any]) -> [String: Any] {
    let pts = (j["pts"] as? [[Double]]) ?? []
    let roles = Set((j["roles"] as? [String]) ?? []), subs = Set((j["subs"] as? [String]) ?? [])
    var r0: Any = NSNull()
    for (i, pt) in pts.enumerated() where pt.count == 2 {
        let r = roleAt(pt[0], pt[1])
        if i == 0, let r = r { r0 = r }
        if let r = r, roles.contains(r[0]) || subs.contains(r[1]) { return ["ok": true, "hit": i, "r0": r0] }
    }
    return ["ok": true, "hit": -1, "r0": r0]
}

func handle(_ j: [String: Any]) -> [String: Any] {
    let t = j["t"] as? String ?? ""
    switch t {
    case "status":
        return ["ok": true, "trusted": AXIsProcessTrusted(), "pid": Int(getpid()), "v": 2, "caps": ["media", "syskey", "focus", "hot"]]
    case "prompt":
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        return ["ok": true, "trusted": AXIsProcessTrustedWithOptions(opts)]
    case "key":
        postKey(vk: j["vk"] as? Int ?? 0, down: j["down"] as? Bool ?? true, mods: j["mods"] as? [String: Any]); return ["ok": true]
    case "text":
        postText(j["s"] as? String ?? ""); return ["ok": true]
    case "move":
        postMove(dx: j["dx"] as? Double ?? 0, dy: j["dy"] as? Double ?? 0); return ["ok": true]
    case "click":
        postClick(button: j["button"] as? String ?? "left", count: j["count"] as? Int ?? 1); return ["ok": true]
    case "drag":
        setDrag(j["on"] as? Bool ?? false); return ["ok": true]
    case "scroll":
        postScroll(dx: j["dx"] as? Double ?? 0, dy: j["dy"] as? Double ?? 0); return ["ok": true]
    case "media":
        postMedia(Int32(j["k"] as? Int ?? -1)); return ["ok": true]
    case "syskey":
        postSysKey(vk: j["vk"] as? Int ?? 0, mods: j["mods"] as? [String: Any]); return ["ok": true]
    case "focus":
        return focused()
    case "hot":
        return hot(j)
    default:
        return ["ok": false, "error": "unknown t: \(t)"]
    }
}

// ---------- Unix ソケットのサーバー ----------
unlink(sockPath)
let fd = socket(AF_UNIX, SOCK_STREAM, 0)
guard fd >= 0 else { log("socket() failed"); exit(1) }
var addr = sockaddr_un(); addr.sun_family = sa_family_t(AF_UNIX)
let pathBytes = Array(sockPath.utf8CString)
guard pathBytes.count <= MemoryLayout.size(ofValue: addr.sun_path) else { log("socket path too long"); exit(1) }
withUnsafeMutablePointer(to: &addr.sun_path) { p in p.withMemoryRebound(to: CChar.self, capacity: pathBytes.count) { dst in for (i, b) in pathBytes.enumerated() { dst[i] = b } } }
let len = socklen_t(MemoryLayout<sa_family_t>.size + pathBytes.count)
guard withUnsafePointer(to: &addr, { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, len) } }) == 0 else { log("bind() failed: \(String(cString: strerror(errno)))"); exit(1) }
chmod(sockPath, 0o600)
guard listen(fd, 4) == 0 else { log("listen() failed"); exit(1) }
log("listening on \(sockPath) trusted=\(AXIsProcessTrusted())")
signal(SIGPIPE, SIG_IGN)

// 接続ごとにスレッドを分ける。サーバは入力の接続と、見張り（焦点・カーソルの下の部品）の接続を別に持つので、
// 見張りの問い合わせが入力を待たせない
func serve(_ c: Int32) {
    log("client connected")
    var buf = [UInt8](repeating: 0, count: 65536); var pending = Data()
    while true {
        let n = read(c, &buf, buf.count)
        if n <= 0 { break }
        pending.append(buf, count: n)
        while let nl = pending.firstIndex(of: 10) {
            let line = pending.subdata(in: 0..<nl); pending.removeSubrange(0...nl)
            var reply: [String: Any] = ["ok": false, "error": "bad json"]
            if let j = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any] { reply = handle(j) }
            if let out = try? JSONSerialization.data(withJSONObject: reply) { var o = out; o.append(10); _ = o.withUnsafeBytes { write(c, $0.baseAddress, o.count) } }
        }
    }
    close(c); log("client disconnected")
}

while true {
    let c = accept(fd, nil, nil)
    if c < 0 { continue }
    Thread.detachNewThread { serve(c) }
}
