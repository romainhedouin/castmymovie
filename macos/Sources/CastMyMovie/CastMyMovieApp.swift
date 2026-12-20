import AppKit
import SwiftUI

@main
@MainActor
enum Entry {
    static func main() {
        let args = CommandLine.arguments
        if args.contains("--smoke-test") {
            SmokeTest.run()
        }
        #if DEBUG
        if let i = args.firstIndex(of: "--snapshots") {
            guard i + 1 < args.count else {
                FileHandle.standardError.write(Data("--snapshots needs a folder\n".utf8))
                exit(2)
            }
            Snapshots.run(directory: URL(fileURLWithPath: args[i + 1]))
        }
        #endif
        signal(SIGPIPE, SIG_IGN)
        CastMyMovieApp.main()
    }
}

struct CastMyMovieApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    var body: some Scene {
        Window("CastMyMovie", id: "main") {
            RootView(model: AppModel.shared)
        }
        .windowResizability(.contentMinSize)
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("Open Movie…") { MoviePanel.choose { AppModel.shared.open(url: $0) } }
                    .keyboardShortcut("o")
                Divider()
                Button("Show Backend Log") { AppModel.shared.showLog() }
            }
            CommandGroup(after: .appInfo) {
                Button("Check for Updates…") { AppModel.shared.checkForUpdatesFromMenu() }
            }
            CommandGroup(replacing: .help) {
                Link("castmymovie on GitHub", destination: URL(string: "https://github.com/romainhedouin/castmymovie")!)
            }
        }
    }
}

private struct EventBox: @unchecked Sendable {
    let event: NSEvent
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private var keyMonitor: Any?

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Run from `swift run` there is no bundle: without this the window would not take focus and had no Dock icon.
        if !Bundle.main.bundlePath.hasSuffix(".app") {
            NSApp.setActivationPolicy(.regular)
            NSApp.activate(ignoringOtherApps: true)
        }
        AppModel.shared.start()
        installKeyMonitor()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard let url = urls.first(where: { $0.isFileURL }) else { return }
        AppModel.shared.open(url: url)
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        let model = AppModel.shared
        if let question = model.quitWarning {
            let alert = NSAlert()
            alert.messageText = question
            alert.informativeText = "Anything not finished is thrown away."
            alert.addButton(withTitle: "Quit")
            alert.addButton(withTitle: "Cancel")
            if alert.runModal() != .alertFirstButtonReturn { return .terminateCancel }
        }
        Task {
            await model.shutdown()
            NSApp.reply(toApplicationShouldTerminate: true)
        }
        return .terminateLater
    }

    // MARK: player keys

    /// Space, the arrows: only while casting, and only when no text field has the keyboard.
    private func installKeyMonitor() {
        keyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            let box = EventBox(event: event)
            let consumed = MainActor.assumeIsolated { Self.handle(key: box.event) }
            return consumed ? nil : event
        }
    }

    private static var lastSeek: TimeInterval = 0

    private static func handle(key event: NSEvent) -> Bool {
        let model = AppModel.shared
        guard model.isCasting, NSApp.modalWindow == nil, NSApp.keyWindow?.attachedSheet == nil,
              event.modifierFlags.intersection([.command, .control, .option]).isEmpty else { return false }
        if NSApp.keyWindow?.firstResponder is NSText { return false }
        switch event.keyCode {
        case 49:                           // space: a held key must not pause and resume
            if !event.isARepeat { model.togglePause() }
        case 123, 124, 125, 126:           // arrows: a held key repeats, at most one seek per 0.25 s
            if event.isARepeat && event.timestamp - lastSeek < 0.25 { return true }
            lastSeek = event.timestamp
            switch event.keyCode {
            case 123: model.seek(by: -10)
            case 124: model.seek(by: 10)
            case 125: model.seek(by: -120)
            default: model.seek(by: 120)
            }
        default: return false
        }
        return true
    }
}
