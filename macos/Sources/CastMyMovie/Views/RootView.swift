import SwiftUI

struct RootView: View {
    let model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            if let title = stepTitle {
                HeaderBar(title: title)
                Divider()
            }
            if let update = model.update {
                UpdateBanner(notice: update) { model.update = nil }
                Divider()
            }
            content
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .frame(minWidth: 620, idealWidth: 640, maxWidth: 680, minHeight: 540, idealHeight: 720)
        .background(Color(nsColor: .windowBackgroundColor))
        .alert("\(model.existsPrompt?.name ?? "The file") already exists.",
               isPresented: Binding(get: { model.existsPrompt != nil }, set: { _ in })) {
            Button("Use the existing file") { model.answerExists("use") }
            Button("Convert again (overwrite)") { model.answerExists("overwrite") }
            Button("Cancel", role: .cancel) { model.answerExists(nil) }
        } message: {
            Text("It was converted earlier. You can play it as it is, or convert the movie again.")
        }
        .alert("Stop converting?",
               isPresented: Binding(get: { model.confirmingCancel }, set: { model.confirmingCancel = $0 })) {
            Button("Stop converting", role: .destructive) { model.cancelJob() }
            Button("Keep going", role: .cancel) {}
        } message: {
            Text("The part done so far is thrown away. Nothing is left on disk.")
        }
    }

    private var stepTitle: String? {
        switch model.screen {
        case .pick: return "1 · Pick a movie"
        case .working:
            if model.jobKind == .scan { return "2 · Checking your movie" }
            return model.jobReturn == .player ? "4 · Play it on your TV" : "3 · Choose the quality"
        case .choose: return "3 · Choose the quality"
        case .ready, .tv, .player: return "4 · Play it on your TV"
        case .starting, .setup, .failed: return nil
        }
    }

    @ViewBuilder private var content: some View {
        switch model.screen {
        case .starting: StartingView()
        case .setup: SetupView(model: model)
        case .pick: PickView(model: model)
        case .working: JobView(model: model)
        case .choose: ChooseView(model: model)
        case .ready: ReadyView(model: model)
        case .tv: TVView(model: model)
        case .player: PlayerView(model: model)
        case .failed: FailedView(model: model)
        }
    }
}

struct HeaderBar: View {
    let title: String

    var body: some View {
        HStack {
            Text(title).font(.title3.weight(.semibold))
            Spacer()
            Text("castmymovie").font(.callout).foregroundStyle(.tertiary)
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 12)
        .background(.bar)
    }
}

struct UpdateBanner: View {
    let notice: UpdateNotice
    let dismiss: () -> Void

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: "arrow.down.circle.fill").foregroundStyle(Color.accentColor)
            Text("castmymovie \(notice.version) is available")
            Spacer()
            Button("Download") { NSWorkspace.shared.open(notice.url) }
                .controlSize(.small)
            Button { dismiss() } label: { Image(systemName: "xmark") }
                .buttonStyle(.plain)
                .foregroundStyle(.secondary)
                .accessibilityLabel("Dismiss")
        }
        .padding(.horizontal, 20)
        .padding(.vertical, 8)
        .background(Color.accentColor.opacity(0.10))
    }
}

struct StartingView: View {
    var body: some View {
        VStack(spacing: 12) {
            ProgressView()
            Text("Starting…").foregroundStyle(.secondary)
        }
    }
}
