import SwiftUI

struct TerminalSelection: Identifiable {
    let deployment, key, seat: String
    let id = UUID()
}

struct TerminalReview: View {
    let cli: CLI
    let version: String
    let target: TerminalSelection
    let report: (String) -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var session: TerminalControl?
    @State private var preview: TerminalPreview?
    @State private var writeAccess = false
    @State private var confirming = false
    @State private var error: String?
    @State private var expired = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("Review terminal action").font(.title2)
            if let error {
                Text(error).foregroundStyle(.secondary)
            } else if let p = preview?.proposal {
                ScrollView {
                    VStack(alignment: .leading, spacing: 7) {
                        ReportField("Action", value: p.action.capitalized)
                        ReportField("Team", value: p.team)
                        ReportField("Deployment", value: p.deployment)
                        ReportField("Seat", value: p.seat)
                        ReportField("Configuration", value: p.configuration_worktree)
                        ReportField("Target worktree", value: p.target_worktree)
                        ReportField("Role", value: p.role ?? "Unavailable")
                        ReportField("Model", value: p.model ?? "Unavailable")
                        ReportField("Effort", value: p.effort ?? "Unavailable")
                        ReportField("Access", value: p.access ?? "Unavailable")
                        ReportField("Generation", value: generation(p.generation))
                        if let old = p.previous_generation {
                            ReportField("Previous generation", value: generation(old))
                        }
                        ReportField("Graph enrollment", value: p.graph_enrollment ?? "Unavailable")
                        ReportField("Graph revision", value: p.graph_revision ?? "Unavailable")
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
                if p.action == "launch" {
                    Toggle("Request workspace write", isOn: $writeAccess)
                        .disabled(confirming)
                }
                if expired { Text("Preview expired. Close and review again.") }
            } else { ProgressView("Checking terminal availability") }
            HStack {
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction).disabled(confirming)
                if let preview, let session, !expired, error == nil {
                    Button("Confirm \(preview.proposal.action)") {
                        guard !confirming else { return }
                        confirming = true
                        Task {
                            let message: String
                            do {
                                let receipt = try await session.confirm(preview)
                                message = [receipt.state.replacingOccurrences(of: "_", with: " ").capitalized,
                                           receipt.message, receipt.receipt_reference].compactMap { $0 }.joined(separator: " · ")
                            } catch {
                                message = "Outcome unconfirmed. Inspect the original seat before another action."
                            }
                            report("\(target.seat) · \(target.deployment) · \(message)")
                            dismiss()
                        }
                    }.disabled(confirming || (preview.proposal.action == "launch" &&
                        (preview.proposal.access == "workspace-write") != writeAccess))
                }
            }
        }
        .padding(20).frame(minWidth: 450, idealWidth: 550, minHeight: 220, maxHeight: 640)
        .interactiveDismissDisabled(confirming)
        .task(id: writeAccess) {
            let requestedWrite = writeAccess
            session?.close()
            session = nil
            preview = nil
            expired = false
            error = nil
            do {
                let connection = try TerminalControl(cli: cli)
                session = connection
                try await connection.connect(version: version)
                let result = try await connection.preview(deployment: target.deployment, key: target.key,
                                                          seat: target.seat, write: requestedWrite)
                try Task.checkCancellation()
                guard session === connection else { return }
                preview = result
                try await Task.sleep(for: .seconds(result.expires_in_seconds))
                expired = true
            } catch {
                guard !Task.isCancelled else { return }
                self.error = "Terminal controls unavailable. \(error.localizedDescription)"
                session?.close()
            }
        }
        .onDisappear { session?.close() }
    }

    private func generation(_ g: TerminalGeneration) -> String {
        [g.state.replacingOccurrences(of: "_", with: " ").capitalized, g.lineage,
         g.epoch.map { "epoch \($0)" }, g.thread].compactMap { $0 }.joined(separator: " · ")
    }
}
