// mac-screen — この Mac の画面を ScreenCaptureKit で取り続け、JPEG を <dir>/.frame.jpg に書く常駐プロセス。
// Remote Code の拡張 mactab.py が MJPEG にして鍵盤ページの上半分へ流す。
// 使い方: mac-screen <dir> [最大幅=1280] [fps=12] [JPEG品質=0.55]
//   <dir>/.want の更新時刻が 5 秒以内のときだけ取る（誰も見ていないときは止めて CPU を使わない）
//   <dir>/.frame.jpg に最新の1枚（一時ファイルに書いて rename）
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
let wantURL = dir.appendingPathComponent(".want"), frameURL = dir.appendingPathComponent(".frame.jpg"), tmpURL = dir.appendingPathComponent(".frame.tmp")
let iso: ISO8601DateFormatter = { let f = ISO8601DateFormatter(); f.timeZone = TimeZone.current; return f }()
func log(_ s: String) { print("\(iso.string(from: Date())) \(s)"); fflush(stdout) }

func wanted() -> Bool {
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
        do { try data.write(to: tmpURL, options: .atomic); _ = try? FileManager.default.replaceItemAt(frameURL, withItemAt: tmpURL) } catch { log("write failed: \(error)") }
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
RunLoop.main.run()
