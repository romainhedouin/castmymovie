import SwiftUI

/// Any job with progress: checking the movie, converting it, getting an on-the-fly cast ready.
struct JobView: View {
    let model: AppModel

    private var heading: String {
        if let label = model.progress?.label, !label.isEmpty { return label }
        switch model.jobKind {
        case .scan: return "Analyzing"
        case .convert: return "Getting started"
        case .prepare: return "Getting ready"
        }
    }

    private var movieName: String? { model.jobName ?? (model.jobKind == .scan ? nil : model.scan?.name) }

    private var needsReencode: Bool {
        model.jobKind == .convert && model.analysis?.plan.video == "encode"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            if let name = movieName {
                Text(name).font(.headline).lineLimit(1).truncationMode(.middle)
            }
            if let error = model.jobError {
                ErrorBox(message: error)
                HStack {
                    Spacer()
                    Button("Back") { model.leaveFailedJob() }
                        .keyboardShortcut(.defaultAction)
                        .controlSize(.large)
                }
            } else {
                progressCard
                if needsReencode {
                    Label("This needs a re-encode, which takes a while.", systemImage: "hourglass")
                        .foregroundStyle(Palette.warn)
                }
                HStack {
                    Spacer()
                    Button(model.jobCancelling ? "Cancelling…" : "Cancel") { model.requestCancel() }
                        .keyboardShortcut(.cancelAction)
                        .controlSize(.large)
                        .disabled(model.jobCancelling)
                }
            }
            Spacer(minLength: 0)
        }
        .padding(20)
    }

    private var progressCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(heading).font(.title3.weight(.semibold))
                Spacer()
                if let p = model.progress, let f = p.fraction {
                    Text("\(Int((min(max(f, 0), 1) * 100).rounded()))%")
                        .font(.title3.monospacedDigit())
                }
            }
            if let f = model.progress?.fraction {
                ProgressView(value: min(max(f, 0), 1))
            } else {
                ProgressView().progressViewStyle(.linear)
            }
            HStack(spacing: 16) {
                if let speed = Format.speed(model.progress?.speed) {
                    Label(speed, systemImage: "speedometer")
                }
                if let left = Format.timeLeft(model.progress?.eta) {
                    Label(left, systemImage: "clock")
                }
                if let extra = model.progress?.extra, !extra.isEmpty {
                    Text(extra)
                }
                Spacer()
            }
            .font(.callout.monospacedDigit())
            .foregroundStyle(.secondary)
            .labelStyle(.titleAndIcon)
        }
        .card(padding: 16)
    }
}
