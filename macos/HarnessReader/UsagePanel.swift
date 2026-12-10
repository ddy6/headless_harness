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
        }
        .accessibilityElement(children: .contain)
        .task {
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
        VStack(alignment: .leading, spacing: 10) {
            if usage.coverage.threads == 0 {
                Text("No thread observations in this period.").foregroundStyle(.secondary)
            } else {
                counters("Root tokens", usage.totals.root)
                counters("Child tokens", usage.totals.child)
            }
            Divider()
            ReportField("Collection", value: usage.enabled ? "Enabled" : "Disabled")
            DisclosureGroup("Coverage and retention") {
                VStack(alignment: .leading, spacing: 6) {
                    ReportField("Retention", value: "\(usage.retention_days) days")
                    ReportField("Coverage", value: usage.coverage_mode)
                    ReportField("Observed threads", value: "\(usage.coverage.threads)")
                    ReportField("Baseline intervals", value: "\(usage.coverage.baseline_intervals)")
                    ReportField("Counter gaps", value: "\(usage.coverage.counter_gaps)")
                }.padding(.vertical, 4)
            }
            DisclosureGroup("Report identity and refresh") {
                VStack(alignment: .leading, spacing: 6) {
                    Text(report.deployment).font(.callout.monospaced()).textSelection(.enabled)
                    ReportField("Refreshed", value: report.refreshed_at)
                }.padding(.vertical, 4)
            }
            DisclosureGroup("Observed time") {
                VStack(alignment: .leading, spacing: 6) {
                    timing(usage.timing.summary)
                    ForEach(usage.timing.days.keys.sorted(by: >), id: \.self) { date in
                        if let day = usage.timing.days[date] {
                            DisclosureGroup("\(date) UTC") { timing(day) }
                        }
                    }
                }.padding(.vertical, 4)
            }
        }
        .accessibilityElement(children: .contain)
    }

    private func counters(_ title: String, _ values: TokenCounts) -> some View {
        DisclosureGroup("\(title) · \(values.totalTokens.formatted())") {
            ReportField("Total", value: values.totalTokens.formatted())
            ReportField("Input", value: values.inputTokens.formatted())
            ReportField("Cached input (subset)", value: values.cachedInputTokens.formatted())
            ReportField("Cache write input", value: values.cacheWriteInputTokens.formatted())
            ReportField("Output", value: values.outputTokens.formatted())
            ReportField("Reasoning output (subset)", value: values.reasoningOutputTokens.formatted())
        }
    }

    @ViewBuilder private func timing(_ day: Day) -> some View {
        ReportField("Connected seconds", value: day.connected_seconds.formatted())
        ReportField("Active seconds", value: day.active_seconds.formatted())
        ReportField("Tokens per managed root-hour", value: day.tokens_per_hour?.formatted() ?? "Unavailable")
            .help("Time is summed across managed roots with matching observations.")
        ReportField("Token samples", value: day.token_samples.formatted())
        ReportField("Clock gaps", value: day.clock_gaps.formatted())
    }
}
