import SwiftUI

struct UsagePanel: View {
    let cli: CLI
    let deployment: String
    let seat: String?
    var observedSeats: ([String]) -> Void = { _ in }
    @State private var report: UsageResponse?
    @State private var error: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let report { UsageSummary(report: report) }
            else if let error {
                Label("Usage unavailable", systemImage: "exclamationmark.circle")
                Text(error).textSelection(.enabled)
            } else { ProgressView("Reading usage") }
        }.task {
            report = nil
            error = nil
            do {
                let response = try await cli.usage(deployment: deployment, seat: seat)
                try Task.checkCancellation()
                report = response
                if seat == nil { observedSeats(Array(response.usage.seats.keys)) }
            } catch {
                if !Task.isCancelled { self.error = error.localizedDescription }
            }
        }
    }
}

private struct UsageSummary: View {
    let report: UsageResponse
    var usage: Usage { report.usage }

    var body: some View {
        Text(report.deployment).font(.caption.monospaced()).textSelection(.enabled)
        LabeledContent("Refreshed", value: report.refreshed_at)
        LabeledContent("Collection", value: usage.enabled ? "Enabled" : "Disabled")
        LabeledContent("Retention", value: "\(usage.retention_days) days")
        LabeledContent("Observed threads", value: "\(usage.coverage.threads)")
        LabeledContent("Baseline intervals", value: "\(usage.coverage.baseline_intervals)")
        LabeledContent("Counter gaps", value: "\(usage.coverage.counter_gaps)")
        if usage.coverage.threads == 0 {
            Text("No thread observations in this period.").foregroundStyle(.secondary)
        } else {
            counters("Root tokens", usage.totals.root)
            counters("Child tokens", usage.totals.child)
        }
        Text("Observed time").font(.headline)
        timing(usage.timing.summary)
        ForEach(usage.timing.days.keys.sorted(by: >), id: \.self) { date in
            if let day = usage.timing.days[date] {
                DisclosureGroup("\(date) UTC") { timing(day) }
            }
        }
    }

    private func counters(_ title: String, _ values: TokenCounts) -> some View {
        DisclosureGroup("\(title) · \(values.totalTokens.formatted())") {
            LabeledContent("Input", value: values.inputTokens.formatted())
            LabeledContent("Cached input (subset)", value: values.cachedInputTokens.formatted())
            LabeledContent("Cache write input", value: values.cacheWriteInputTokens.formatted())
            LabeledContent("Output", value: values.outputTokens.formatted())
            LabeledContent("Reasoning output (subset)", value: values.reasoningOutputTokens.formatted())
        }
    }

    @ViewBuilder private func timing(_ day: Day) -> some View {
        LabeledContent("Connected seconds", value: day.connected_seconds.formatted())
        LabeledContent("Active seconds", value: day.active_seconds.formatted())
        LabeledContent("Tokens per managed root-hour", value: day.tokens_per_hour?.formatted() ?? "Unavailable")
            .help("Time is summed across managed roots with matching observations.")
        LabeledContent("Token samples", value: day.token_samples.formatted())
        LabeledContent("Clock gaps", value: day.clock_gaps.formatted())
    }
}
