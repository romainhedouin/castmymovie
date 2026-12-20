import AppKit
import Foundation
import Observation

enum Screen: Equatable {
    case starting      // waiting for the backend's `ready`
    case setup         // ffmpeg is missing
    case pick
    case working       // a job with progress: scan, convert, prepare_stream
    case choose
    case ready
    case tv
    case player
    case failed        // the backend could not start or stopped
}

enum JobKind: Equatable {
    case scan, convert, prepare
}

enum Quality: Equatable {
    case preset(String)
    case custom
}

enum StartMode: Equatable {
    case full, onTheFly
}

struct ExistsPrompt: Identifiable, Equatable {
    var name: String
    var id: String { name }
}

struct UpdateNotice: Equatable {
    var version: String
    var url: URL
}

@MainActor
@Observable
final class AppModel {
    static let shared = AppModel()

    // MARK: state shown by the views

    var screen: Screen = .starting
    var ready: ReadyInfo?
    var failure: String?            // why the `.failed` screen is shown
    var checkingSetup = false

    // pick
    var movies: [Movie] = []
    var moviesLoading = false
    var moviesError: String?
    var movieFilter = ""

    // job (scan / convert / prepare_stream)
    var jobKind: JobKind = .scan
    var jobReturn: Screen = .pick
    var progress: ProgressInfo?
    var jobError: String?
    var jobCancelling = false
    var existsPrompt: ExistsPrompt?
    var confirmingCancel = false
    var jobName: String?            // the file a scan is about, shown while `scan` still holds the previous movie

    // choose
    var scan: ScanResult?
    var audioIndex: Int?
    var subtitleID: Int?
    var forceH264 = false
    var quality: Quality = .preset("weak")
    var customText = "8"
    var startMode: StartMode = .full
    var options: OptionsResult?
    var analysis: AnalyzeResult?
    var analysisPending = false
    var analysisError: String?

    // ready
    var outcome: Outcome?

    // tv
    var receivers: [Receiver] = []
    var discovering = false
    var discoverError: String?
    var selectedReceiverID: String?
    var startText = ""
    var castStarting = false
    var castError: String?

    // player
    var player: PlayerInfo?
    var castEnded: CastEnded?

    // extras
    var update: UpdateNotice?

    // MARK: wiring

    /// What requests go through. Nil in snapshots and previews: the model then only shows what it was given.
    @ObservationIgnored var client: BackendClient?
    @ObservationIgnored var backend: Backend?
    @ObservationIgnored private var pendingOpen: URL?
    @ObservationIgnored private var analysisGeneration = 0
    @ObservationIgnored private var analysisTask: Task<Void, Never>?
    @ObservationIgnored private var optionsGeneration = 0
    @ObservationIgnored private var discoverGeneration = 0
    @ObservationIgnored private var moviesGeneration = 0
    @ObservationIgnored private var updateChecked = false
    @ObservationIgnored private var restarting = false
    @ObservationIgnored private var castStartCancelled = false
    @ObservationIgnored private var manualReceivers: [Receiver] = []  // TVs added by IP: discovery must not drop them

    var isLive: Bool { client != nil }

    // MARK: backend lifecycle

    func start() {
        resetAll()
        screen = .starting
        let b = Backend()
        b.onEvent = { [weak self] in self?.handle(event: $0) }
        b.onExit = { [weak self] status in self?.backendExited(status: status) }
        do {
            try b.start()
        } catch {
            fail((error as? BackendError)?.message ?? error.localizedDescription)
            return
        }
        backend = b
        client = b
    }

    func restart() {
        guard !restarting else { return }
        restarting = true
        let old = backend
        backend = nil
        client = nil
        Task {
            await old?.shutdown(timeout: 0.5)
            start()
            restarting = false
        }
    }

    func shutdown() async {
        await backend?.shutdown()
    }

    private func backendExited(status: Int32) {
        fail("The backend stopped unexpectedly (exit code \(status)).")
    }

    private func fail(_ message: String) {
        failure = message
        castStarting = false
        clearJobPrompts()
        screen = .failed
    }

    private func resetAll() {
        failure = nil
        ready = nil
        movies = []
        scan = nil
        outcome = nil
        analysis = nil
        options = nil
        player = nil
        castEnded = nil
        receivers = []
        manualReceivers = []
        selectedReceiverID = nil
        progress = nil
        jobError = nil
        jobName = nil
        castStarting = false
        castError = nil
    }

    func showLog() {
        let url = backend?.logURL ?? BackendPaths.logFile
        if FileManager.default.fileExists(atPath: url.path) {
            NSWorkspace.shared.activateFileViewerSelecting([url])
        } else {
            NSWorkspace.shared.open(BackendPaths.logDirectory)
        }
    }

    private func isExit(_ error: Error) -> Bool {
        (error as? BackendError)?.code == BackendError.exited
    }

    private func message(_ error: Error) -> String {
        (error as? BackendError)?.message ?? error.localizedDescription
    }

    // MARK: events

    func handle(event: BackendEvent) {
        switch event {
        case .ready(let info):
            ready = info
            if screen == .starting {
                if info.ffmpeg { enterPick() } else { screen = .setup }
                checkForUpdatesOnLaunch()
            }
        case .progress(let p):
            progress = p
        case .progressEnd:
            break
        case .player(let p):
            if let target = seekTarget, target.until < Date() || abs(p.position - target.seconds) < 3 { seekTarget = nil }
            player = p
        case .castEnded(let c):
            castEnded = c
        case .unknown:
            break
        }
    }

    // MARK: setup

    func checkAgain() {
        guard let client else { return }
        checkingSetup = true
        Task {
            defer { checkingSetup = false }
            if let info = try? await client.call("hello", as: ReadyInfo.self) {
                ready = info
                if info.ffmpeg { enterPick() }
            }
        }
    }

    // MARK: 1 - pick

    private func enterPick() {
        screen = .pick
        loadMovies()
        if let url = pendingOpen {
            pendingOpen = nil
            open(url: url)
        }
    }

    func loadMovies() {
        guard let client else { return }
        moviesGeneration += 1
        let generation = moviesGeneration
        moviesLoading = true
        moviesError = nil
        Task {
            do {
                let result: MoviesResult = try await client.call("find_movies")
                guard generation == moviesGeneration else { return }
                movies = result.movies
            } catch {
                guard generation == moviesGeneration, !isExit(error) else { return }
                moviesError = message(error)
            }
            if generation == moviesGeneration { moviesLoading = false }
        }
    }

    /// A file chosen, dropped, or opened with the app.
    func open(url: URL) {
        switch screen {
        case .starting:
            pendingOpen = url
        case .pick, .choose:
            scanMovie(path: url.path)
        default:
            break
        }
    }

    // MARK: 2 - scan

    func scanMovie(path: String) {
        guard let client, screen != .working else { return }
        // The movie being replaced is gone from the screen: a late reply about it must not land on the new one.
        analysisTask?.cancel()
        analysisGeneration += 1
        optionsGeneration += 1
        analysisPending = false
        beginJob(.scan, returnTo: .pick, name: (path as NSString).lastPathComponent)
        Task {
            do {
                let result: ScanResult = try await client.call("scan", ["path": path])
                scanned(result)
            } catch {
                jobFailed(error)
            }
        }
    }

    private func scanned(_ result: ScanResult) {
        scan = result
        audioIndex = result.audios.count >= 2 ? result.defaultAudio : nil  // like the wizard: asked only with 2+
        subtitleID = nil
        forceH264 = false
        quality = .preset("weak")
        customText = "8"
        startMode = .full
        options = nil
        analysis = nil
        analysisError = nil
        outcome = nil
        startText = ""
        castEnded = nil
        player = nil
        screen = .choose
        refreshOptions()
        scheduleAnalyze(delay: 0)
    }

    private func beginJob(_ kind: JobKind, returnTo: Screen, name: String? = nil) {
        jobKind = kind
        jobReturn = returnTo
        jobName = name ?? scan?.name
        progress = nil
        jobError = nil
        jobCancelling = false
        clearJobPrompts()
        screen = .working
    }

    /// The "Stop converting?" and "already exists" alerts belong to one job: none may outlive it.
    private func clearJobPrompts() {
        confirmingCancel = false
        existsPrompt = nil
    }

    /// A scan that did not produce a movie leaves nothing of the movie it was replacing: the backend dropped it too.
    private func discardMovie() {
        scan = nil
        analysis = nil
        options = nil
        outcome = nil
        analysisError = nil
    }

    private func jobFailed(_ error: Error) {
        clearJobPrompts()
        if isExit(error) { return }
        let e = error as? BackendError
        if e?.isCancelled == true {
            if jobKind == .scan { discardMovie() }
            screen = jobReturn
            return
        }
        jobError = message(error)
    }

    /// The error box's way back.
    func leaveFailedJob() {
        clearJobPrompts()
        jobError = nil
        if jobKind == .scan { discardMovie() }
        screen = jobReturn
    }

    func requestCancel() {
        if jobKind == .convert && analysis?.plan.video == "encode" {
            confirmingCancel = true
        } else {
            cancelJob()
        }
    }

    func cancelJob() {
        guard let client else { return }
        jobCancelling = true
        Task { try? await client.run("cancel") }
    }

    // MARK: 3 - choose

    var hevcQuestionShown: Bool {
        (options?.hevcQuestion ?? false) || (forceH264 && scan?.video.codec?.uppercased().contains("HEVC") == true)
    }

    var presets: [Preset] { options?.presets ?? [] }

    var customMbps: Double? {
        let text = customText.trimmingCharacters(in: .whitespaces).replacingOccurrences(of: ",", with: ".")
        guard let v = Double(text), v.isFinite, v > 0 else { return nil }
        return v
    }

    var currentMbps: Double? {
        switch quality {
        case .custom: return customMbps
        case .preset(let key):
            if let p = presets.first(where: { $0.key == key }) { return p.mbps }
            return ["weak": 6.0, "good": 10.0, "great": 20.0, "original": 1000.0][key]
        }
    }

    var effectiveOnTheFly: Bool { (analysis?.canStream ?? false) && startMode == .onTheFly }

    var primaryTitle: String {
        guard let a = analysis else { return "Continue" }
        if effectiveOnTheFly { return "Prepare" }
        if !a.plan.changes { return "Continue" }
        switch a.plan.mode {
        case "remux": return "Remux"
        case "re-encode": return "Convert"
        default: return "Continue"
        }
    }

    var canContinue: Bool { analysis != nil && !analysisPending && currentMbps != nil && analysisError == nil }

    func choose(audio index: Int?) {
        guard index != audioIndex else { return }
        audioIndex = index
        refreshOptions()
        scheduleAnalyze()
    }

    func choose(subtitle id: Int?) {
        guard id != subtitleID else { return }
        subtitleID = id
        scheduleAnalyze()
    }

    func choose(forceH264 value: Bool) {
        guard value != forceH264 else { return }
        forceH264 = value
        refreshOptions()
        scheduleAnalyze()
    }

    func choose(quality value: Quality) {
        guard value != quality else { return }
        quality = value
        scheduleAnalyze()
    }

    func set(customText text: String) {
        guard text != customText else { return }
        customText = text
        quality = .custom  // typing a number is choosing it
        scheduleAnalyze()
    }

    func choose(startMode mode: StartMode) {
        startMode = mode
    }

    func refreshOptions() {
        guard let client else { return }
        optionsGeneration += 1
        let generation = optionsGeneration
        let args: [String: Any] = ["audio_index": audioIndex as Any? ?? NSNull(), "force_h264": forceH264]
        Task {
            guard let result = try? await client.call("options", args, as: OptionsResult.self),
                  generation == optionsGeneration else { return }
            options = result
        }
    }

    /// Asks the backend to analyze the current choices, after a short pause so that typing a number or clicking
    /// through options sends one request. A reply that is no longer the latest is dropped.
    func scheduleAnalyze(delay: Double = 0.15) {
        guard let client else { return }
        analysisTask?.cancel()
        analysisGeneration += 1
        let generation = analysisGeneration
        guard let mbps = currentMbps else {
            analysisPending = false
            return
        }
        analysisPending = true
        let args: [String: Any] = [
            "audio_index": audioIndex as Any? ?? NSNull(),
            "force_h264": forceH264,
            "max_mbps": mbps,
            "subtitle_id": subtitleID as Any? ?? NSNull(),
        ]
        analysisTask = Task {
            if delay > 0 {
                try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
                if Task.isCancelled || generation != analysisGeneration { return }
            }
            do {
                let result: AnalyzeResult = try await client.call("analyze", args)
                guard generation == analysisGeneration else { return }
                analysis = result
                analysisError = nil
                if !result.canStream { startMode = .full }
            } catch {
                guard generation == analysisGeneration, !isExit(error) else { return }
                analysisError = message(error)
            }
            if generation == analysisGeneration { analysisPending = false }
        }
    }

    func goBackToPick() {
        analysisTask?.cancel()
        analysisGeneration += 1
        closeMovie()
    }

    func closeMovie() {
        scan = nil
        analysis = nil
        outcome = nil
        player = nil
        castEnded = nil
        castError = nil
        screen = .pick
        loadMovies()
        guard let client else { return }
        Task { try? await client.run("close_movie") }
    }

    func continueFromChoose() {
        guard canContinue, screen == .choose else { return }
        if effectiveOnTheFly {
            prepareStream()
        } else {
            runConvert(existing: "ask", returnTo: .choose)
        }
    }

    // MARK: convert / prepare

    func runConvert(existing: String, returnTo: Screen? = nil) {
        guard let client else { return }
        if returnTo != nil && screen == .working { return }
        if let returnTo { beginJob(.convert, returnTo: returnTo) } else { jobError = nil; jobCancelling = false; progress = nil }
        existsPrompt = nil
        Task {
            do {
                let result: Outcome = try await client.call("convert", ["existing": existing])
                finished(outcome: result)
            } catch let e as BackendError where e.code == "output_exists" {
                let path = e.path ?? analysis?.outputPath ?? "The converted file"
                existsPrompt = ExistsPrompt(name: (path as NSString).lastPathComponent)
            } catch {
                jobFailed(error)
            }
        }
    }

    func answerExists(_ answer: String?) {
        existsPrompt = nil
        guard let answer else {
            screen = jobReturn
            return
        }
        runConvert(existing: answer)
    }

    func prepareStream() {
        guard let client, screen != .working else { return }
        beginJob(.prepare, returnTo: .choose)
        Task {
            do {
                let result: Outcome = try await client.call("prepare_stream")
                finished(outcome: result)
            } catch {
                jobFailed(error)
            }
        }
    }

    private func finished(outcome result: Outcome) {
        clearJobPrompts()
        outcome = result
        player = nil
        castEnded = nil
        castError = nil
        screen = .ready
    }

    // MARK: 4 - tv

    var selectedReceiver: Receiver? { receivers.first { $0.id == selectedReceiverID } }

    var movieDuration: Double { outcome?.duration ?? scan?.duration ?? 0 }

    var startValidation: StartTime.Result { StartTime.validate(startText, duration: movieDuration) }

    var canStartCast: Bool {
        if case .ok = startValidation { return selectedReceiver != nil }
        return false
    }

    func playOnTV() {
        castError = nil
        castEnded = nil
        screen = .tv
        if receivers.isEmpty { discover() }
    }

    func discover() {
        guard let client else { return }
        discoverGeneration += 1
        let generation = discoverGeneration
        discovering = true
        discoverError = nil
        castError = nil
        Task {
            do {
                let result: ReceiversResult = try await client.call("discover", ["timeout": 4])
                guard generation == discoverGeneration else { return }
                let found = Set(result.receivers.map(\.id))
                receivers = result.receivers + manualReceivers.filter { !found.contains($0.id) }
                if selectedReceiver == nil { selectedReceiverID = receivers.first?.id }
            } catch {
                guard generation == discoverGeneration, !isExit(error) else { return }
                discoverError = message(error)
            }
            if generation == discoverGeneration { discovering = false }
        }
    }

    func searchAgain() {
        receivers = manualReceivers
        if selectedReceiver == nil { selectedReceiverID = nil }
        discover()
    }

    /// Returns the error to show in the sheet, or nil when the TV was added.
    func addReceiver(ip: String) async -> String? {
        guard let client else { return "Not connected." }
        do {
            let result: ReceiverResult = try await client.call("receiver_from_ip", ["ip": ip])
            if !receivers.contains(where: { $0.id == result.receiver.id }) { receivers.append(result.receiver) }
            if !manualReceivers.contains(where: { $0.id == result.receiver.id }) { manualReceivers.append(result.receiver) }
            selectedReceiverID = result.receiver.id
            return nil
        } catch {
            return message(error)
        }
    }

    func startCast() {
        guard let client, screen == .tv, let receiver = selectedReceiver, case .ok(let start) = startValidation,
              !castStarting else { return }
        castStarting = true
        castStartCancelled = false
        castError = nil
        castEnded = nil
        player = nil
        Task {
            do {
                // The reply's content is not used: the receiver is the one picked, so an odd reply cannot hide a live cast.
                try await client.run("cast_start", ["receiver_id": receiver.id, "start": start])
                castStarting = false
                if castStartCancelled {
                    // The start had already gone through when Cancel was pressed: stop the cast that is now playing.
                    castStartCancelled = false
                    send("cast_stop")
                    return
                }
                seekTarget = nil
                screen = .player
            } catch {
                castStarting = false
                castStartCancelled = false
                if isExit(error) { return }
                if (error as? BackendError)?.isCancelled == true { return }
                castError = message(error)
            }
        }
    }

    func cancelCastStart() {
        guard let client else { return }
        if castStarting { castStartCancelled = true }
        Task { try? await client.run("cancel") }
    }

    // MARK: player

    /// While a seek is on its way the slider keeps the position the user picked, instead of jumping back to the
    /// TV's old position for a moment.
    var seekTarget: (seconds: Double, until: Date)?

    var isCasting: Bool { screen == .player && castEnded == nil }

    func togglePause() { send("toggle_pause") }
    func seek(by delta: Double) { send("seek_by", ["delta": delta]) }
    func seek(to seconds: Double) {
        seekTarget = (seconds, Date().addingTimeInterval(1.5))
        send("seek_to", ["seconds": seconds])
    }
    func stopCast() { send("cast_stop") }

    private func send(_ cmd: String, _ args: [String: Any] = [:]) {
        guard let client else { return }
        Task { try? await client.run(cmd, args) }
    }

    // after the cast

    func castAgain() {
        castEnded = nil
        player = nil
        castError = nil
        startText = ""
        screen = .tv
        if receivers.isEmpty { discover() }
    }

    func chooseAnotherTV() {
        castEnded = nil
        player = nil
        castError = nil
        startText = ""
        selectedReceiverID = nil
        receivers = manualReceivers
        screen = .tv
        discover()
    }

    func convertFullyThenCast() {
        guard screen == .player else { return }
        runConvert(existing: "ask", returnTo: .player)
    }

    // MARK: quitting

    /// What would be lost by quitting now, for the confirmation: nil when nothing.
    var quitWarning: String? {
        if castStarting || isCasting { return "Stop casting and quit?" }
        if screen == .working && jobError == nil && jobKind != .scan { return "Stop converting and quit?" }
        return nil
    }

    // MARK: updates

    func checkForUpdatesOnLaunch() {
        guard !updateChecked, let current = UpdateChecker.currentVersion else { return }
        updateChecked = true
        let defaults = UserDefaults.standard
        // A banner found earlier shows again until the app is updated, even when the check is not due.
        if let version = defaults.string(forKey: Self.updateVersionKey),
           let text = defaults.string(forKey: Self.updateURLKey), let url = URL(string: text),
           Version.isNewer(version, than: current) {
            update = UpdateNotice(version: version, url: url)
        } else {
            forgetUpdate()
        }
        let last = defaults.double(forKey: Self.lastUpdateCheckKey)
        guard Date().timeIntervalSince1970 - last > 24 * 3600 else { return }
        Task {
            do {
                record(updateCheck: try await UpdateChecker.newerRelease())  // nil: up to date, which counts as a check
            } catch {}
        }
    }

    private static let lastUpdateCheckKey = "lastUpdateCheck"
    private static let updateVersionKey = "updateVersion"
    private static let updateURLKey = "updateURL"

    private func forgetUpdate() {
        UserDefaults.standard.removeObject(forKey: Self.updateVersionKey)
        UserDefaults.standard.removeObject(forKey: Self.updateURLKey)
    }

    /// A request that got an answer: the time is kept either way, the banner only while a newer release exists.
    private func record(updateCheck notice: UpdateNotice?) {
        let defaults = UserDefaults.standard
        defaults.set(Date().timeIntervalSince1970, forKey: Self.lastUpdateCheckKey)
        if let notice {
            defaults.set(notice.version, forKey: Self.updateVersionKey)
            defaults.set(notice.url.absoluteString, forKey: Self.updateURLKey)
        } else {
            forgetUpdate()
        }
        update = notice
    }

    func checkForUpdatesFromMenu() {
        Task {
            let alert = NSAlert()
            guard let current = UpdateChecker.currentVersion else {
                alert.messageText = "This is a development build"
                alert.informativeText = "Updates are checked in the packaged app."
                alert.runModal()
                return
            }
            do {
                let notice = try await UpdateChecker.newerRelease()
                record(updateCheck: notice)
                if let notice {
                    alert.messageText = "castmymovie \(notice.version) is available"
                    alert.informativeText = "You have \(current)."
                    alert.addButton(withTitle: "Download")
                    alert.addButton(withTitle: "Later")
                    if alert.runModal() == .alertFirstButtonReturn { NSWorkspace.shared.open(notice.url) }
                } else {
                    alert.messageText = "You're up to date"
                    alert.informativeText = "castmymovie \(current) is the latest version."
                    alert.runModal()
                }
            } catch {
                alert.messageText = "Could not check for updates"
                alert.informativeText = error.localizedDescription
                alert.runModal()
            }
        }
    }
}
