#if DEBUG
import AppKit
import SwiftUI

/// `--snapshots <dir>` (debug builds): every screen with sample data, light and dark, as PNG files. The model is built
/// without a backend, so nothing here talks to Python.
@MainActor
enum Snapshots {
    struct Scenario {
        var name: String
        var height: CGFloat = 720
        var setup: (AppModel) -> Void
    }

    static func run(directory: URL) -> Never {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        var count = 0
        for (index, scenario) in scenarios.enumerated() {
            for (suffix, appearance) in [("light", NSAppearance.Name.aqua), ("dark", NSAppearance.Name.darkAqua)] {
                let model = AppModel()
                scenario.setup(model)
                let name = String(format: "%02d-%@-%@.png", index + 1, scenario.name, suffix)
                if render(model, height: scenario.height, appearance: appearance, to: directory.appendingPathComponent(name)) {
                    count += 1
                } else {
                    FileHandle.standardError.write(Data("could not render \(name)\n".utf8))
                }
            }
        }
        print("wrote \(count) snapshots to \(directory.path)")
        exit(count == scenarios.count * 2 ? 0 : 1)
    }

    private static func render(_ model: AppModel, height: CGFloat, appearance: NSAppearance.Name, to url: URL) -> Bool {
        let size = NSSize(width: 640, height: height)
        let hosting = NSHostingView(rootView: RootView(model: model).environment(\.controlActiveState, .key))
        let window = NSWindow(contentRect: NSRect(origin: .zero, size: size), styleMask: [.titled, .resizable],
                              backing: .buffered, defer: false)
        window.appearance = NSAppearance(named: appearance)
        window.contentView = hosting
        window.setContentSize(size)
        hosting.frame = NSRect(origin: .zero, size: size)
        // far outside any screen: controls only draw as active (prominent buttons, accent colours) in a key window
        window.setFrame(NSRect(origin: NSPoint(x: -30000, y: -30000), size: window.frame.size), display: false)
        window.makeKeyAndOrderFront(nil)
        defer { window.orderOut(nil) }
        window.layoutIfNeeded()
        // let SwiftUI finish its layout passes and any `.task`
        for _ in 0..<4 {
            RunLoop.main.run(until: Date().addingTimeInterval(0.05))
            hosting.layoutSubtreeIfNeeded()
        }
        guard let rep = hosting.bitmapImageRepForCachingDisplay(in: hosting.bounds) else { return false }
        hosting.cacheDisplay(in: hosting.bounds, to: rep)
        guard let png = rep.representation(using: .png, properties: [:]) else { return false }
        return (try? png.write(to: url)) != nil
    }

    // MARK: sample data

    static let movies: [Movie] = [
        Movie(path: "/Users/me/Movies/My Movie (2020).mp4", name: "My Movie (2020).mp4", size: 2.11e9,
              sizeText: "2.11 GB", folder: "~/Movies", mtime: 1_765_000_000, converted: true),
        Movie(path: "/Users/me/Downloads/Another.Movie.2014.1080p.BluRay.x265.10bit.DTS-HD.MA.5.1-GROUP.mkv",
              name: "Another.Movie.2014.1080p.BluRay.x265.10bit.DTS-HD.MA.5.1-GROUP.mkv", size: 8.4e9,
              sizeText: "8.40 GB", folder: "~/Downloads", mtime: 1_764_000_000, converted: false),
        Movie(path: "/Users/me/Downloads/Short film.mov", name: "Short film.mov", size: 640e6, sizeText: "640 MB",
              folder: "~/Downloads", mtime: 1_763_000_000, converted: false),
        Movie(path: "/Users/me/Desktop/Holiday 2023.mp4", name: "Holiday 2023.mp4", size: 1.2e9, sizeText: "1.20 GB",
              folder: "~/Desktop", mtime: 1_762_000_000, converted: false),
        Movie(path: "/Users/me/Documents/Family/Birthday.avi", name: "Birthday.avi", size: 980e6, sizeText: "980 MB",
              folder: "~/Documents/Family", mtime: 1_761_000_000, converted: true),
    ]

    static let scan = ScanResult(
        path: "/Users/me/Downloads/My Movie 2020 1080p HEVC 5.1.mkv", name: "My Movie 2020 1080p HEVC 5.1.mkv",
        folder: "~/Downloads", size: 2.11e9, sizeText: "2.11 GB", duration: 9285, durationText: "2:34:45",
        video: VideoInfo(codec: "HEVC", width: 1920, height: 1080, fps: 23.976, text: "HEVC 1920×1080  23.976 fps"),
        audios: [AudioTrack(index: 1, label: "#1  eng  AAC 5.1(side)", lang: "eng"),
                 AudioTrack(index: 2, label: "#2  fre  AC3 5.1(side)  (Version française)", lang: "fre")],
        defaultAudio: 1, bitrate: BitrateInfo(avgMbps: 4.2, peakMbps: 9.1),
        subtitles: [SubtitleChoice(id: 0, label: "eng  in the movie (track #3)", lang: "eng", kind: "track", file: nil),
                    SubtitleChoice(id: 1, label: "fre  My Movie.fr.srt", lang: "fre", kind: "file", file: "/x.srt")],
        subtitleSummary: "1 in the movie (eng) · 1 file next to it",
        outputPath: "/Users/me/Downloads/My Movie 2020 1080p HEVC 5.1.cast.mp4", outputExists: false)

    static let options = OptionsResult(hevcQuestion: true, presets: [
        Preset(key: "weak", name: "Weak Wi-Fi", mbps: 6, limitText: "6 Mbit/s",
               who: "2.4 GHz or far from the router (safest)", preview: "re-encode (slow)", mode: "re-encode"),
        Preset(key: "good", name: "Good Wi-Fi", mbps: 10, limitText: "10 Mbit/s", who: "5 GHz in the same room",
               preview: "instant remux", mode: "remux"),
        Preset(key: "great", name: "Great Wi-Fi", mbps: 20, limitText: "20 Mbit/s", who: "5 GHz with a strong signal",
               preview: "instant remux", mode: "remux"),
        Preset(key: "original", name: "Original", mbps: 1000, limitText: "no cap",
               who: "keep the quality, only fix what is incompatible", preview: "ready as is", mode: "as-is"),
    ])

    static let reencodeAnalysis = AnalyzeResult(
        checks: [Check(name: "Container", ok: false, detail: "MKV: remux to MP4"),
                 Check(name: "Video codec", ok: true, detail: "HEVC Main 10, level 4.1"),
                 Check(name: "Resolution", ok: true, detail: "1920×1080"),
                 Check(name: "Audio", ok: true, detail: "AAC 5.1"),
                 Check(name: "Bitrate", ok: false, detail: "peak 9.1 Mbit/s is over the 6 Mbit/s limit: re-encode with a hard cap"),
                 Check(name: "HDR", ok: nil, detail: "HDR10 source: colours will look flat, not tone-mapped")],
        plan: Plan(mode: "re-encode", video: "encode", audio: "copy", changes: true,
                   steps: ["video to H.264 at most 6 Mbit/s", "remux to MP4"], preview: "re-encode (slow)"),
        canStream: true, outputPath: "/x.cast.mp4", outputExists: false)

    static let remuxAnalysis = AnalyzeResult(
        checks: [Check(name: "Container", ok: false, detail: "MKV: remux to MP4"),
                 Check(name: "Video codec", ok: true, detail: "H.264 High, level 4.1"),
                 Check(name: "Audio", ok: true, detail: "AAC 5.1")],
        plan: Plan(mode: "remux", video: "copy", audio: "copy", changes: true, steps: ["remux to MP4"],
                   preview: "instant remux"),
        canStream: false, outputPath: "/x.cast.mp4", outputExists: false)

    static let fileOutcome = Outcome(
        kind: "file", video: "/Users/me/Downloads/My Movie 2020 1080p HEVC 5.1.cast.mp4",
        name: "My Movie 2020 1080p HEVC 5.1.cast.mp4", sizeText: "1.20 GB", seconds: 41.2, secondsText: "00:41",
        converted: true, asIs: false, duration: 9285, durationText: "2:34:45",
        verification: Verification(ok: true, verdict: "peak 4.5 Mbit/s (limit 6)", decodeSpeed: 31, problems: []),
        subtitles: [SubtitleFile(path: "/x/My Movie.cast.fre.vtt", name: "My Movie.cast.fre.vtt")], subtitleFailed: nil)

    static let streamOutcome = Outcome(
        kind: "stream", video: nil, name: "My Movie 2020 1080p HEVC 5.1.mkv", sizeText: nil, seconds: 12,
        secondsText: "00:12", converted: nil, asIs: nil, duration: 9280.5, durationText: "2:34:40",
        verification: nil, subtitles: [], subtitleFailed: "fre  My Movie.fr.srt")

    static let receivers = [
        Receiver(id: "a1b2c3", name: "Living Room TV", model: "Google TV", host: "192.168.1.20", port: 8009,
                 label: "Living Room TV  (Google TV, 192.168.1.20)"),
        Receiver(id: "d4e5f6", name: "Bedroom", model: "Chromecast Ultra", host: "192.168.1.31", port: 8009,
                 label: "Bedroom  (Chromecast Ultra, 192.168.1.31)"),
    ]

    static func player(state: String = "playing") -> PlayerInfo {
        PlayerInfo(position: 3041.2, length: 9285, positionText: "50:41", lengthText: "2:34:45", state: state,
                   notice: "TV reconnected", buffer: BufferInfo(seconds: 55, text: "≈ 55 s", word: "comfortable"),
                   link: LinkInfo(text: "1.0 Mbit/s (needs 0.7) · 12 ms", verdict: "good"),
                   encoder: EncoderInfo(frontier: 2480, speed: 8.4, ahead: 1020, slow: false,
                                        text: "encoded to 41:20 (8.4x)  17 min ahead"), measuring: false)
    }

    private static func chosen(_ m: AppModel, analysis: AnalyzeResult) {
        m.scan = scan
        m.options = options
        m.analysis = analysis
        m.audioIndex = 1
        m.screen = .choose
    }

    static var scenarios: [Scenario] {
        [
            Scenario(name: "setup", height: 540) { $0.screen = .setup },
            Scenario(name: "pick") { m in
                m.screen = .pick
                m.movies = movies
                m.update = UpdateNotice(version: "0.5.0", url: URL(string: "https://github.com")!)
            },
            Scenario(name: "pick-loading", height: 540) { m in m.screen = .pick; m.moviesLoading = true },
            Scenario(name: "checking", height: 480) { m in
                m.screen = .working
                m.jobKind = .scan
                m.scan = nil
                m.progress = ProgressInfo(label: "Analyzing", done: 1200, total: 9285, fraction: 0.13, speed: 62.5,
                                          eta: 3, extra: "")
            },
            Scenario(name: "choose", height: 1280) { m in
                chosen(m, analysis: reencodeAnalysis)
                m.subtitleID = 1
            },
            Scenario(name: "choose-remux", height: 820) { m in
                var single = scan
                single.audios = [scan.audios[0]]
                single.subtitles = []
                single.subtitleSummary = "none"
                m.scan = single
                m.options = OptionsResult(hevcQuestion: false, presets: options.presets)
                m.analysis = remuxAnalysis
                m.audioIndex = nil
                m.screen = .choose
            },
            Scenario(name: "converting", height: 480) { m in
                chosen(m, analysis: reencodeAnalysis)
                m.screen = .working
                m.jobKind = .convert
                m.progress = ProgressInfo(label: "Encoding", done: 812.4, total: 7385, fraction: 0.11, speed: 8.4,
                                          eta: 782, extra: "412 MB")
            },
            Scenario(name: "error", height: 480) { m in
                chosen(m, analysis: reencodeAnalysis)
                m.screen = .working
                m.jobKind = .convert
                m.jobError = "ffmpeg failed: No space left on device. Free some space and try again."
            },
            Scenario(name: "failed", height: 540) { m in
                m.screen = .failed
                m.failure = "The backend stopped unexpectedly (exit code 1)."
            },
            Scenario(name: "ready", height: 480) { m in
                m.scan = scan
                m.outcome = fileOutcome
                m.screen = .ready
            },
            Scenario(name: "ready-stream", height: 480) { m in
                m.scan = scan
                m.outcome = streamOutcome
                m.screen = .ready
            },
            Scenario(name: "tv", height: 600) { m in
                m.scan = scan
                m.outcome = fileOutcome
                m.screen = .tv
                m.receivers = receivers
                m.selectedReceiverID = receivers[0].id
            },
            Scenario(name: "tv-empty", height: 600) { m in
                m.scan = scan
                m.outcome = fileOutcome
                m.screen = .tv
                m.startText = "3:00:00"
            },
            Scenario(name: "tv-starting", height: 480) { m in
                m.scan = scan
                m.outcome = fileOutcome
                m.screen = .tv
                m.receivers = receivers
                m.selectedReceiverID = receivers[0].id
                m.castStarting = true
            },
            Scenario(name: "tv-error", height: 600) { m in
                m.scan = scan
                m.outcome = fileOutcome
                m.screen = .tv
                m.receivers = receivers
                m.selectedReceiverID = receivers[0].id
                m.castError = "The TV never came to download the movie."
            },
            Scenario(name: "player", height: 640) { m in
                m.scan = scan
                m.outcome = streamOutcome
                m.receivers = receivers
                m.selectedReceiverID = receivers[0].id
                m.screen = .player
                m.player = player()
            },
            Scenario(name: "player-slow", height: 640) { m in
                m.scan = scan
                m.outcome = fileOutcome
                m.receivers = receivers
                m.selectedReceiverID = receivers[0].id
                m.screen = .player
                var p = player(state: "buffering")
                p.buffer = BufferInfo(seconds: 3, text: "≈ 3 s", word: "critical")
                p.link = LinkInfo(text: "0.4 Mbit/s (needs 0.7) · 80 ms", verdict: "poor")
                p.encoder = EncoderInfo(frontier: 3100, speed: 0.9, ahead: 59, slow: true,
                                        text: "encoded to 51:40 (0.9x)  59 s ahead")
                m.player = p
            },
            Scenario(name: "player-ended", height: 800) { m in
                m.scan = scan
                m.outcome = streamOutcome
                m.receivers = receivers
                m.selectedReceiverID = receivers[0].id
                m.screen = .player
                m.player = player(state: "ended")
                m.castEnded = CastEnded(failed: true, stoppedByUser: false,
                                        message: "The TV stopped playing and did not come back.")
            },
        ]
    }
}
#endif
