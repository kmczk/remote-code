// mac-screen — この Mac の画面を ScreenCaptureKit で取り続け、最新の 1 枚の JPEG をメモリに持つ常駐プロセス。
// Remote Code のサーバ（mactab.py）が Unix ソケット <dir>/.screen.sock で 1 枚ずつ受け取り、iOS アプリへ送る。
// 使い方: mac-screen <dir> [最大幅=1280] [fps=12] [JPEG品質=0.55]
//   見ている人がいるとき（ソケットで枚を求められてから 5 秒以内か、<dir>/.want の更新時刻が 5 秒以内）だけ取る
//   ソケットの命令（1 行の JSON。返事は 1 行の JSON、frame はその後に JPEG の本体）:
//     {"t":"frame","after":<秒>,"wait":<秒>} → after より新しい枚が出るまで最長 wait 秒待つ。{"ok":true,"at":<秒>,"len":<バイト>} と本体。無ければ len 0
//     {"t":"stat"}                           → {"ok":true,"at":<最後の枚の時刻>,"frames":<枚数>}（見ている人の印にはしない）
//   前は枚ごとに <dir>/.frame.jpg に書いていた。見ている間はずっと書き続け、本人の Mac で 1 日 30GB を超えた（2026-12-02）。
//   SSD を傷めるので、ディスクには書かない
// 必要な許可: システム設定 → プライバシーとセキュリティ → 画面収録とシステムオーディオ録音 にこのバイナリを追加。
import Foundation
import ScreenCaptureKit
import CoreImage
import ImageIO
import UniformTypeIdentifiers

let args = CommandLine.arguments
guard args.count > 1 else { print("usage: mac-screen <dir> [maxWidth] [fps] [quality]"); exit(2) }
let dir = URL(fileURLWithPath: args[1])
let maxW = args.count > 2 ? Int(args[2]) ?? 1280 : 1280
let fps = args.count > 3 ? Double(args[3]) ?? 12 : 12
let quality = args.count > 4 ? Double(args[4]) ?? 0.55 : 0.55
let wantURL = dir.appendingPathComponent(".want"), sockPath = dir.appendingPathComponent(".screen.sock").path
// 前の作りが残した写しは消す（古いサーバが古い枚を出さないように）
try? FileManager.default.removeItem(at: dir.appendingPathComponent(".frame.jpg"))
try? FileManager.default.removeItem(at: dir.appendingPathComponent(".frame.tmp"))
let iso: ISO8601DateFormatter = { let f = ISO8601DateFormatter(); f.timeZone = TimeZone.current; return f }()
func log(_ s: String) { print("\(iso.string(from: Date())) \(s)"); fflush(stdout) }

// 最新の 1 枚（メモリだけ）。cond で守り、新しい枚が来たら待っている要求を起こす
let cond = NSCondition()
var latest = Data(), latestAt = 0.0, frameCount = 0
var lastAsked = 0.0   // ソケットで枚を求められた時刻

func now() -> Double { Date().timeIntervalSince1970 }

func wanted() -> Bool {
    cond.lock(); let asked = lastAsked; cond.unlock()
    if now() - asked < 5 { return true }
    guard let a = try? FileManager.default.attributesOfItem(atPath: wantURL.path), let m = a[.modificationDate] as? Date else { return false }
    return Date().timeIntervalSince(m) < 5
}

final class Output: NSObject, SCStreamOutput, SCStreamDelegate {
    let ctx = CIContext(options: [.cacheIntermediates: false])
    var frames = 0, lastLog = Date()
    func stream(_ stream: SCStream, didOutputSampleBuffer sb: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, sb.isValid, let pb = CMSampleBufferGetImageBuffer(sb) else { return }
        if !wanted() { return }
        let ci = CIImage(cvPixelBuffer: pb)
        guard let cg = ctx.createCGImage(ci, from: ci.extent) else { return }
        writeFrame(cg)
    }
    func writeFrame(_ cg: CGImage) {
        let data = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else { return }
        CGImageDestinationAddImage(dest, cg, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        guard CGImageDestinationFinalize(dest) else { return }
        cond.lock()
        latest = data as Data
        latestAt = (now() * 1e6).rounded() / 1e6   // 返事に小数 6 桁で書くので、その桁にそろえる
        frameCount += 1
        cond.broadcast()
        cond.unlock()
        frames += 1; lastFrameAt = Date()
        if frames == 1 || Date().timeIntervalSince(lastLog) > 60 { log("frames \(frames) (\(cg.width)x\(cg.height), \(data.length) bytes)"); lastLog = Date() }
    }
    func stream(_ stream: SCStream, didStopWithError error: Error) { log("stream stopped: \(error)"); exit(1) }
}

let out = Output()
var streamRef: SCStream? = nil
var filterRef: SCContentFilter? = nil
var confRef: SCStreamConfiguration? = nil
var lastFrameAt = Date.distantPast
Task {
    do {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
        guard let display = content.displays.first else { log("no display"); exit(1) }
        let filter = SCContentFilter(display: display, excludingWindows: [])
        let conf = SCStreamConfiguration()
        let scale = min(1.0, Double(maxW) / Double(display.width))
        conf.width = Int(Double(display.width) * scale); conf.height = Int(Double(display.height) * scale)
        conf.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
        conf.pixelFormat = kCVPixelFormatType_32BGRA
        conf.showsCursor = true
        conf.queueDepth = 3
        let stream = SCStream(filter: filter, configuration: conf, delegate: out)
        try stream.addStreamOutput(out, type: .screen, sampleHandlerQueue: DispatchQueue(label: "mactab.screen"))
        try await stream.startCapture()
        streamRef = stream; filterRef = filter; confRef = conf
        log("capturing display \(display.width)x\(display.height) -> \(conf.width)x\(conf.height) @\(fps)fps q\(quality)")
    } catch {
        log("capture failed (画面収録の許可が無い可能性): \(error)"); exit(1)
    }
}
// 画面が静止していると SCStream はフレームを送らない。見ている人がいて 2 秒以上フレームが無ければ静止画を1枚取る
Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { _ in
    guard wanted(), Date().timeIntervalSince(lastFrameAt) > 2.0, let f = filterRef, let c = confRef else { return }
    Task {
        if let cg = try? await SCScreenshotManager.captureImage(contentFilter: f, configuration: c) { out.writeFrame(cg) }
    }
}

// ---------- Unix ソケットのサーバー ----------
func writeAll(_ c: Int32, _ d: Data) -> Bool {
    return d.withUnsafeBytes { (raw: UnsafeRawBufferPointer) -> Bool in
        guard var p = raw.baseAddress else { return true }
        var left = raw.count
        while left > 0 {
            let n = write(c, p, left)
            if n < 0 && errno == EINTR { continue }
            if n <= 0 { return false }
            p += n; left -= n
        }
        return true
    }
}

func handle(_ c: Int32, _ j: [String: Any]) -> Bool {
    switch j["t"] as? String ?? "" {
    case "frame":
        let after = (j["after"] as? NSNumber)?.doubleValue ?? 0
        let wait = min(max((j["wait"] as? NSNumber)?.doubleValue ?? 0, 0), 25)
        let deadline = Date(timeIntervalSinceNow: wait)
        cond.lock()
        lastAsked = now()
        while latestAt <= after + 1e-5 && Date() < deadline {
            _ = cond.wait(until: deadline)
            lastAsked = now()
        }
        let fresh = latestAt > after + 1e-5 && !latest.isEmpty
        let data = fresh ? latest : Data(), at = latestAt
        cond.unlock()
        var head = Data(String(format: "{\"ok\":true,\"at\":%.6f,\"len\":%d}\n", at, data.count).utf8)
        head.append(data)
        return writeAll(c, head)
    case "stat":
        cond.lock(); let at = latestAt, n = frameCount; cond.unlock()
        return writeAll(c, Data(String(format: "{\"ok\":true,\"at\":%.6f,\"frames\":%d}\n", at, n).utf8))
    default:
        return writeAll(c, Data("{\"ok\":false,\"error\":\"unknown t\"}\n".utf8))
    }
}

func serve(_ c: Int32) {
    var buf = [UInt8](repeating: 0, count: 4096); var pending = Data()
    loop: while true {
        let n = read(c, &buf, buf.count)
        if n <= 0 { break }
        pending.append(buf, count: n)
        while let nl = pending.firstIndex(of: 10) {
            let line = pending.subdata(in: pending.startIndex..<nl); pending.removeSubrange(pending.startIndex...nl)
            let j = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any] ?? [:]
            if !handle(c, j) { break loop }
        }
    }
    close(c)
}

unlink(sockPath)
let sfd = socket(AF_UNIX, SOCK_STREAM, 0)
guard sfd >= 0 else { log("socket() failed"); exit(1) }
var addr = sockaddr_un(); addr.sun_family = sa_family_t(AF_UNIX)
let pathBytes = Array(sockPath.utf8CString)
guard pathBytes.count <= MemoryLayout.size(ofValue: addr.sun_path) else { log("socket path too long"); exit(1) }
withUnsafeMutablePointer(to: &addr.sun_path) { p in p.withMemoryRebound(to: CChar.self, capacity: pathBytes.count) { dst in for (i, b) in pathBytes.enumerated() { dst[i] = b } } }
let alen = socklen_t(MemoryLayout<sa_family_t>.size + pathBytes.count)
guard withUnsafePointer(to: &addr, { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(sfd, $0, alen) } }) == 0 else { log("bind() failed: \(String(cString: strerror(errno)))"); exit(1) }
chmod(sockPath, 0o600)
guard listen(sfd, 8) == 0 else { log("listen() failed"); exit(1) }
signal(SIGPIPE, SIG_IGN)
log("listening on \(sockPath)")
Thread.detachNewThread {
    while true {
        let c = accept(sfd, nil, nil)
        if c < 0 { continue }
        Thread.detachNewThread { serve(c) }
    }
}
RunLoop.main.run()
