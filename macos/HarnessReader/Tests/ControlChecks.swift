import Foundation

// This executable also acts as a control CLI on its private stdin/stdout pipes.
@main
struct ControlChecks {
    static func check(_ condition: Bool, _ message: String) throws {
        if !condition { throw ReaderError(message) }
    }

    static func main() async throws {
        if CommandLine.arguments.dropFirst().first == "teams" { try fixture(); return }
        let cli = try CLI(path: CommandLine.arguments[0], stateHome: "")
        let helper = try TerminalControl(cli: cli)
        defer { helper.close() }
        try await helper.connect(version: "harness fixture")
        let target = try await helper.preview(deployment: "one", key: "linked", seat: "engine", access: .readOnly)
        let receipt = try await helper.confirm(target)
        try check(target.proposal.wait_summary == nil && receipt.proposal.wait_summary == nil,
                  "Legacy preview invented a WAIT policy.")
        try check(receipt.state == "window_requested" && receipt.proposal.role == "engineer", "Wrong terminal receipt.")
        let repeatReceipt = try await helper.confirm(target)
        try check(repeatReceipt.message == receipt.message, "Duplicate receipt changed.")
        let live = try await helper.preview(deployment: "live", key: "linked", seat: "engine", access: .inherited)
        let attached = try await helper.confirm(live)
        try check(live.proposal.wait_summary == "WAIT auto → native · parent · command · idle"
                  && attached.proposal == live.proposal, "Reattach lost the current WAIT summary.")
        for provider in ["claude", "qwen"] {
            let proposal = try await helper.preview(deployment: provider, key: "linked", seat: "engine",
                                                    access: .operatorControlled)
            try check(proposal.proposal.access == "operator-controlled" && proposal.proposal.provider == provider,
                      "Operator preview lost provider or access.")
        }
        for mismatch in ["missing-provider", "wrong-access"] {
            do {
                _ = try await helper.preview(deployment: mismatch, key: "linked", seat: "engine",
                                             access: .operatorControlled)
            } catch { continue }
            throw ReaderError("Accepted mismatched operator preview.")
        }
        let managedClaude = try? await helper.preview(deployment: "claude", key: "linked", seat: "engine",
                                                     access: .workspaceWrite)
        try check(managedClaude == nil, "Accepted managed workspace-write for an operator provider.")
        for broken in ["foreign", "oversize", "eof"] {
            let client = try TerminalControl(cli: cli)
            defer { client.close() }
            try await client.connect(version: "harness fixture")
            do {
                _ = try await client.preview(deployment: broken, key: "linked", seat: "engine", access: .workspaceWrite)
            } catch { continue }
            throw ReaderError("Accepted \(broken) preview.")
        }
        for phase in ["hello", "preview-terminal", "confirm"] {
            let scratch = ProcessInfo.processInfo.environment["TMPDIR"].map { URL(fileURLWithPath: $0) }
            let directory = (scratch ?? FileManager.default.temporaryDirectory).appendingPathComponent(UUID().uuidString)
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            defer { try? FileManager.default.removeItem(at: directory) }
            try Data(phase.utf8).write(to: directory.appendingPathComponent("hold"))
            let cli = try CLI(path: CommandLine.arguments[0], stateHome: directory.path)
            let gone = try TerminalControl(cli: cli)
            defer { gone.close() }
            let pending = Task {
                try await gone.connect(version: "harness fixture")
                let p = try await gone.preview(deployment: "one", key: "linked", seat: "engine", access: .readOnly)
                _ = try await gone.confirm(p)
            }
            let deadline = ContinuousClock.now + .seconds(4)
            while !FileManager.default.fileExists(atPath: directory.appendingPathComponent("entered").path) {
                try check(ContinuousClock.now < deadline, "Helper did not reach \(phase).")
                try await Task.sleep(for: .milliseconds(10))
            }
            let start = ContinuousClock.now
            gone.close()
            if case .success = await pending.result { throw ReaderError("Closed helper completed \(phase).") }
            try check(start.duration(to: .now) < .seconds(2), "Helper outlived window close during \(phase).")
        }
        print("Passed control handshake, provider/access matching, preview/receipt identity, repeat, bounds, EOF and close during hello, preview and confirm.")
    }

    static func fixture() throws {
        var saved: [String: Any]?
        while let line = readLine() {
            guard let q = try JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
                  let id = q["id"] as? String, let op = q["op"] as? String else { return }
            if let home = ProcessInfo.processInfo.environment["XDG_STATE_HOME"] {
                let directory = URL(fileURLWithPath: home)
                if (try? String(contentsOf: directory.appendingPathComponent("hold"), encoding: .utf8)) == op {
                    try Data(op.utf8).write(to: directory.appendingPathComponent("entered"))
                    Thread.sleep(forTimeInterval: 60)
                    return
                }
            }
            var result: [String: Any]
            switch op {
            case "hello":
                result = ["protocol": 1, "cli_version": "fixture", "terminal_actions": ["launch", "reattach"]]
            case "preview-terminal":
                let deployment = q["deployment"] as? String ?? ""
                if deployment == "eof" { return }
                if deployment == "oversize" {
                    FileHandle.standardOutput.write(Data(repeating: 32, count: 65537))
                    return
                }
                var proposal: [String: Any] = [
                    "deployment": deployment == "foreign" ? "other" : deployment,
                    "team": "local", "seat": "engine", "worktree_key": "linked",
                    "configuration_worktree": "/source", "target_worktree": "/repo", "action": "launch",
                    "role": "engineer", "access": q["access"] ?? "read-only", "generation": ["state": "new"]
                ]
                if ["claude", "qwen"].contains(deployment) { proposal["provider"] = deployment }
                if deployment == "live" {
                    proposal["action"] = "reattach"
                    proposal["generation"] = ["state": "current"]
                    proposal["wait_summary"] = "WAIT auto → native · parent · command · idle"
                }
                if deployment == "wrong-access" {
                    proposal["provider"] = "claude"
                    proposal["access"] = "workspace-write"
                }
                saved = proposal
                result = ["proposal": proposal, "ticket": "session-only", "expires_in_seconds": 120]
            case "confirm":
                guard q["ticket"] as? String == "session-only", let saved else { return }
                result = ["state": "window_requested", "proposal": saved, "message": "Window requested."]
            default: return
            }
            let reply: [String: Any] = ["schema": 1, "id": id, "op": op, "ok": true, "result": result]
            var frame = try JSONSerialization.data(withJSONObject: reply)
            frame.append(10)
            FileHandle.standardOutput.write(frame)
        }
    }
}
