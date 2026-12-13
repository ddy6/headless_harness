import SwiftUI

struct TerminalSelection: Identifiable {
    let deployment, key, seat: String
    let id = UUID()
}

struct TerminalReview: View {
    let cli: CLI
    let version: String
    let target: TerminalSelection
    let reviewed: (TerminalProposal) -> Void
    let report: (String) -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var session: TerminalControl?
    @State private var preview: TerminalPreview?
    @State private var access = LaunchAccess.inherited
    @State private var negotiated = false
    @State private var confirming = false
    @State private var error: String?
    @State private var expired = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Label("Review terminal action", systemImage: "terminal")
                .font(.headline).foregroundStyle(.secondary)
            if let error {
                Text(error).textSelection(.enabled)
                if negotiated { accessPicker }
                Spacer()
            } else if let p = preview?.proposal {
                Text("\(p.action.capitalized) \(p.seat)").font(.title2.bold())
                    .accessibilityAddTraits(.isHeader)
                if let name = p.launch_name { ReportField("Launch name", value: name) }
                ScrollView {
                    VStack(alignment: .leading, spacing: 10) {
                        ReportField("Team", value: p.team)
                        ReportField("Deployment", value: p.deployment)
                        ReportField("Configuration", value: p.configuration_worktree)
                        ReportField("Target worktree", value: p.target_worktree)
                        Divider()
                        if let provider = p.provider { ReportField("Provider", value: provider) }
                        ReportField("Workspace access", value: p.access ?? "Unavailable")
                        if let wait = p.wait_summary { ReportField("WAIT", value: wait) }
                        if let hosts = p.seat_https_hosts { ReportField("Seat HTTPS hosts", value: hosts) }
                        if let permission = p.root_permission { ReportField("Root permission", value: permission) }
                        if let saved = p.saved_launch_default { ReportField("Saved launch default", value: saved) }
                        if let reason = p.retained_reason { ReportField("Retained Codex selected", value: reason) }
                        if let fallback = p.fallback_build?.version { ReportField("Retained option after storage verification", value: fallback) }
                        if let installed = p.installed_build?.version { ReportField("Installed Codex", value: installed) }
                        if p.upgrade_deferred == true { ReportField("Host update", value: "Deferred until cold reconnect") }
                        if let running = p.running_build?.version { ReportField("Connected Codex", value: running) }
                        if let build = p.candidate_build {
                            ReportField("Codex version", value: build.version ?? "Unavailable")
                            if let entry = build.entry { ReportField("Executable", value: entry) }
                        }
                        ReportField("Role", value: p.role ?? "Unavailable")
                        ReportField("Generation", value: generation(p.generation))
                        if let old = p.previous_generation {
                            ReportField("Previous generation", value: generation(old))
                        }
                        DisclosureGroup("Model and graph details") {
                            VStack(alignment: .leading, spacing: 6) {
                                ReportField("Model", value: p.model ?? "Unavailable")
                                ReportField("Effort", value: p.effort ?? "Unavailable")
                                ReportField("Graph enrollment", value: p.graph_enrollment ?? "Unavailable")
                                ReportField("Graph revision", value: p.graph_revision ?? "Unavailable")
                            }.padding(.vertical, 4)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
                if p.action == "launch" {
                    accessPicker
                    if p.access == LaunchAccess.operatorControlled.rawValue {
                        Text("Sign-in, project trust and tool permissions are handled in the provider terminal.")
                            .font(.callout).foregroundStyle(.secondary)
                    }
                }
                if expired { Text("Preview expired. Close and review again.") }
            } else { ProgressView("Checking terminal availability") }
            Divider()
            HStack {
                Spacer()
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
                    }.disabled(confirming || !access.accepts(preview.proposal))
                }
            }
        }
        .padding(20).frame(width: 500, height: 420)
        .interactiveDismissDisabled(confirming)
        .task(id: access) {
            let requested = access
            negotiated = false
            session?.close()
            session = nil
            preview = nil
            expired = false
            error = nil
            do {
                let connection = try TerminalControl(cli: cli)
                session = connection
                try await connection.connect(version: version)
                try Task.checkCancellation()
                negotiated = true
                let result = try await connection.preview(deployment: target.deployment, key: target.key,
                                                          seat: target.seat, access: requested)
                try Task.checkCancellation()
                guard session === connection else { return }
                preview = result
                reviewed(result.proposal)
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

    private var accessPicker: some View {
        Picker("Launch access", selection: Binding(get: { access }, set: { selection in
            guard selection != access, !confirming else { return }
            session?.close()
            preview = nil
            access = selection
        })) {
            Text("Saved or inherited").tag(LaunchAccess.inherited)
            Text("Read-only").tag(LaunchAccess.readOnly)
            Text("Workspace write").tag(LaunchAccess.workspaceWrite)
            Text("Operator-controlled").tag(LaunchAccess.operatorControlled)
        }.disabled(confirming)
    }

    private func generation(_ g: TerminalGeneration) -> String {
        [g.state.replacingOccurrences(of: "_", with: " ").capitalized, g.lineage,
         g.epoch.map { "epoch \($0)" }, g.thread].compactMap { $0 }.joined(separator: " · ")
    }
}
