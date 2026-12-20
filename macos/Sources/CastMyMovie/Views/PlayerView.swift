import SwiftUI

struct PlayerView: View {
    let model: AppModel
    @Local private var dragging = false
    @Local private var dragValue = 0.0

    private var p: PlayerInfo? { model.player }
    private var ended: Bool { model.castEnded != nil || p?.state == "ended" }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(model.outcome?.name ?? model.scan?.name ?? "").font(.title3.weight(.semibold))
                        .lineLimit(2).truncationMode(.middle)
                    Text("Casting to \(model.selectedReceiver?.name ?? "your TV")")
                        .foregroundStyle(.secondary)
                }
                playerCard
                if let ended = model.castEnded { whatNext(ended) }
            }
            .padding(20)
        }
    }

    // MARK: the player

    private var length: Double { max(p?.length ?? model.movieDuration, 1) }

    private var shownPosition: Double {
        if dragging { return dragValue }
        if let t = model.seekTarget, t.until > Date() { return t.seconds }
        return p?.position ?? 0
    }

    private var playerCard: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(spacing: 2) {
                Slider(value: Binding(get: { shownPosition }, set: { dragValue = $0 }), in: 0...length,
                       onEditingChanged: { editing in
                    if editing {
                        dragValue = shownPosition
                        dragging = true
                    } else {
                        dragging = false
                        model.seek(to: dragValue)
                    }
                })
                .disabled(ended)
                HStack {
                    Text(Format.duration(shownPosition)).monospacedDigit()
                    Spacer()
                    Text(p?.lengthText ?? Format.duration(length)).monospacedDigit().foregroundStyle(.secondary)
                }
                .font(.callout)
            }
            controls
            Divider()
            stateLine
            if let buffer = p?.buffer { bufferRow(buffer) }
            if let link = p?.link { linkRow(link) }
            if let enc = p?.encoder { encoderRow(enc) }
            if p?.measuring == true && p?.buffer == nil && p?.link == nil {
                Text("Measuring the link…").font(.callout).foregroundStyle(.secondary)
            }
            if let notice = p?.notice, !notice.isEmpty {
                Text(notice).font(.callout).foregroundStyle(.secondary)
            }
            if !ended {
                Text("space pause   ←/→ ±10 s   ↑/↓ ±2 min")
                    .font(.caption).foregroundStyle(.tertiary)
            }
        }
        .card(padding: 16)
    }

    private var controls: some View {
        HStack(spacing: 8) {
            Button { model.seek(by: -120) } label: { Label("−2 min", systemImage: "gobackward") }
            Button { model.seek(by: -10) } label: { Label("−10 s", systemImage: "gobackward") }
            Button { model.togglePause() } label: {
                Image(systemName: p?.state == "paused" ? "play.fill" : "pause.fill")
                    .frame(width: 34)
            }
            .controlSize(.large)
            .buttonStyle(.borderedProminent)
            .accessibilityLabel(p?.state == "paused" ? "Play" : "Pause")
            Button { model.seek(by: 10) } label: { Label("+10 s", systemImage: "goforward") }
            Button { model.seek(by: 120) } label: { Label("+2 min", systemImage: "goforward") }
            Spacer()
            Button(role: .destructive) { model.stopCast() } label: { Label("Stop", systemImage: "stop.fill") }
        }
        .disabled(ended)
    }

    private var stateLine: some View {
        let (text, color): (String, Color) = {
            switch p?.state {
            case "playing": return ("playing", Palette.good)
            case "paused": return ("paused", Palette.warn)
            case "buffering": return ("buffering…", Palette.warn)
            case "ended": return ("ended", .secondary)
            default: return (ended ? "ended" : "starting…", .secondary)
            }
        }()
        return HStack(spacing: 6) {
            Circle().fill(color).frame(width: 8, height: 8)
            Text(text).fontWeight(.medium).foregroundStyle(color)
        }
    }

    // MARK: rows

    private func row<V: View>(_ label: String, @ViewBuilder _ value: () -> V) -> some View {
        HStack(alignment: .center, spacing: 12) {
            Text(label).foregroundStyle(.secondary).frame(width: 60, alignment: .leading)
            value()
            Spacer(minLength: 0)
        }
        .font(.callout)
    }

    private func bufferRow(_ b: BufferInfo) -> some View {
        let color = Self.bufferColor(b)
        return row("Buffer") {
            ColorBar(fraction: b.seconds / 60, color: color).frame(width: 160)
            Text(b.text ?? "≈ \(Int(b.seconds.rounded())) s")
            Text("(estimate)").foregroundStyle(.secondary)
            Text(b.word ?? Self.bufferWord(b.seconds)).foregroundStyle(color)
        }
    }

    static func bufferColor(_ b: BufferInfo) -> Color {
        if b.word == "refilling" { return Palette.info }
        if b.seconds >= 15 { return Palette.good }
        if b.seconds >= 5 { return Palette.warn }
        return Palette.bad
    }

    static func bufferWord(_ s: Double) -> String { s >= 15 ? "comfortable" : s >= 5 ? "low" : "critical" }

    private func linkRow(_ l: LinkInfo) -> some View {
        let color: Color = {
            switch l.verdict {
            case "good": return Palette.good
            case "fair": return Palette.warn
            case "poor": return Palette.bad
            case "refilling": return Palette.info
            default: return .secondary
            }
        }()
        return row("Link") {
            Text(l.text)
            if let v = l.verdict {
                HStack(spacing: 4) {
                    Circle().fill(color).frame(width: 8, height: 8)
                    Text(v).foregroundStyle(color)
                }
            }
        }
    }

    private func encoderRow(_ e: EncoderInfo) -> some View {
        row("Encoder") {
            Text(e.text)
            if e.slow == true {
                Text("slow: the picture may stall").foregroundStyle(Palette.warn)
            }
        }
    }

    // MARK: what next

    private func whatNext(_ c: CastEnded) -> some View {
        let streaming = model.outcome?.isStream == true
        return VStack(alignment: .leading, spacing: 12) {
            Text("What next?").font(.title3.weight(.semibold))
            if let message = c.message, !message.isEmpty {
                Text(message).foregroundStyle(c.failed ? Palette.bad : .secondary)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            } else if c.stoppedByUser {
                Text("Stopped casting to \(model.selectedReceiver?.name ?? "the TV").").foregroundStyle(.secondary)
            }
            let preferFull = streaming && c.failed
            VStack(spacing: 8) {
                nextButton("Cast it again", prominent: !preferFull) { model.castAgain() }
                if streaming {
                    nextButton("Convert it fully, then cast", prominent: preferFull) { model.convertFullyThenCast() }
                }
                nextButton("Choose another TV", prominent: false) { model.chooseAnotherTV() }
                nextButton("Done with this movie", prominent: false) { model.closeMovie() }
            }
        }
        .card(padding: 16)
    }

    @ViewBuilder private func nextButton(_ title: String, prominent: Bool, action: @escaping () -> Void) -> some View {
        if prominent {
            Button(action: action) { Text(title).frame(maxWidth: .infinity) }
                .buttonStyle(.borderedProminent).controlSize(.large)
        } else {
            Button(action: action) { Text(title).frame(maxWidth: .infinity) }
                .controlSize(.large)
        }
    }
}
