import SwiftUI

struct SetupView: View {
    let model: AppModel
    @Local private var copied = false
    @Local private var triedAgain = false

    private let command = "brew install ffmpeg"

    var body: some View {
        VStack(spacing: 18) {
            Image(systemName: "wrench.and.screwdriver")
                .font(.system(size: 44))
                .foregroundStyle(.secondary)
            Text("castmymovie needs ffmpeg").font(.title2.weight(.semibold))
            Text("ffmpeg does the converting. Install it with Homebrew, then come back here:")
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)

            HStack {
                Text(command)
                    .font(.system(.body, design: .monospaced))
                    .textSelection(.enabled)
                Spacer()
                Button(copied ? "Copied" : "Copy") {
                    Pasteboard.copy(command)
                    copied = true
                }
            }
            .card()
            .frame(maxWidth: 420)

            Link("No Homebrew? Get it at brew.sh", destination: URL(string: "https://brew.sh")!)

            HStack(spacing: 10) {
                Button("Check again") {
                    triedAgain = true
                    model.checkAgain()
                }
                .keyboardShortcut(.defaultAction)
                .controlSize(.large)
                .disabled(model.checkingSetup)
                if model.checkingSetup { ProgressView().controlSize(.small) }
            }
            if triedAgain && !model.checkingSetup && model.ready?.ffmpeg == false {
                Text("ffmpeg is still not found.").font(.callout).foregroundStyle(Palette.warn)
            }
        }
        .padding(32)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

struct FailedView: View {
    let model: AppModel

    var body: some View {
        VStack(spacing: 16) {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.system(size: 44))
                .foregroundStyle(Palette.bad)
            Text("castmymovie stopped working").font(.title2.weight(.semibold))
            Text(model.failure ?? "The backend stopped.")
                .textSelection(.enabled)
                .multilineTextAlignment(.center)
                .frame(maxWidth: 440)
            Text("The log is at \(BackendPaths.logFile.path.replacingOccurrences(of: NSHomeDirectory(), with: "~"))")
                .font(.callout)
                .foregroundStyle(.secondary)
                .textSelection(.enabled)
                .multilineTextAlignment(.center)
            HStack {
                Button("Show Log") { model.showLog() }
                Button("Restart") { model.restart() }
                    .keyboardShortcut(.defaultAction)
            }
            .controlSize(.large)
        }
        .padding(32)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}
