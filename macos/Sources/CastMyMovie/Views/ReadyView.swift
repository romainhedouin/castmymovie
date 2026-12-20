import SwiftUI

struct ReadyView: View {
    let model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            if let outcome = model.outcome {
                card(outcome)
            }
            Spacer(minLength: 0)
            HStack {
                Button("Another movie") { model.closeMovie() }
                    .controlSize(.large)
                if let outcome = model.outcome, !outcome.isStream, let video = outcome.video {
                    Button("Show in Finder") {
                        NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: video)])
                    }
                    .controlSize(.large)
                }
                Spacer()
                Button("Play on your TV") { model.playOnTV() }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
    }

    private func card(_ o: Outcome) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Label("Ready", systemImage: "checkmark.circle.fill")
                .font(.title3.weight(.semibold))
                .foregroundStyle(Palette.good)
            Text(o.name).font(.headline).textSelection(.enabled)
            if o.isStream {
                Text("Playback starts in a few seconds and the movie keeps converting while it plays.")
                    .foregroundStyle(.secondary)
            } else {
                Text(detailLine(o)).foregroundStyle(.secondary)
                if o.asIs == true {
                    Text("The movie plays as it is: nothing had to be converted.").foregroundStyle(.secondary)
                }
            }
            if let v = o.verification {
                if v.ok {
                    line("checkmark", Palette.good, "Verified: duration matches, index at the front, "
                         + "\(v.verdict ?? "bitrate within the limit")"
                         + (v.decodeSpeed.map { ", test decode \(Int($0.rounded()))× real-time" } ?? ""))
                } else {
                    ForEach(v.problems, id: \.self) { line("xmark", Palette.bad, $0) }
                }
            }
            if let failed = o.subtitleFailed {
                line("xmark", Palette.bad, "Subtitles: \(failed) could not be converted, none will show")
            } else {
                ForEach(o.subtitles) { line("checkmark", Palette.good, "Subtitles: \($0.name)") }
            }
        }
        .card(padding: 16)
        .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).strokeBorder(Palette.good.opacity(0.5)))
    }

    private func detailLine(_ o: Outcome) -> String {
        var parts: [String] = []
        if let size = o.sizeText { parts.append(size) }
        parts.append("done in \(o.secondsText ?? Format.duration(o.seconds))")
        return parts.joined(separator: "  ·  ")
    }

    private func line(_ icon: String, _ color: Color, _ text: String) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: icon).foregroundStyle(color).fontWeight(.bold)
            Text(text).fixedSize(horizontal: false, vertical: true)
        }
    }
}
