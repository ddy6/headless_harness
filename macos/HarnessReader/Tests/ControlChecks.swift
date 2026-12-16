import AppKit

// This executable also acts as a control CLI on its private stdin/stdout pipes.
@main
struct ControlChecks {
    static func check(_ condition: Bool, _ message: String) throws {
        if !condition { throw ReaderError(message) }
    }

    static func main() async throws {
        if CommandLine.arguments.dropFirst() == ["--version"] { print("harness 1.0.0"); return }
        if CommandLine.arguments.dropFirst() == ["teams", "--json"] {
            if let home = ProcessInfo.processInfo.environment["XDG_STATE_HOME"] {
                let directory = URL(fileURLWithPath: home)
                if FileManager.default.fileExists(atPath: directory.appendingPathComponent("delay").path) {
                    try Data().write(to: directory.appendingPathComponent("entered"))
                    try await Task.sleep(for: .seconds(3))
                }
            }
            print("""
            {"command":"teams","ok":true,"category":"ok","schema":1,
             "teams":{"refreshed_at":"2026-01-01T00:00:00Z","teams":[]}}
            """)
            return
        }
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
        let setup = try TerminalControl(cli: cli)
        defer { setup.close() }
        try await setup.connectSetup(version: "harness fixture")
        let folder = "/fixture"
        let snapshot = try await setup.inspectCheckout(folder)
        let review = try await setup.prepareSetup(folder, checkout: snapshot, action: .initialize, value: "small-team")
        let applied = try await setup.finishSetup(folder, review: review, readOnly: false)
        try check(applied.state == .applied, "Missing setup receipt.")
        let wrong = try? await setup.finishSetup(folder, review: review, readOnly: true)
        try check(wrong == nil, "Accepted a different checkout's receipt.")
        for (requested, offered, valid) in [
            ("Grove@1", "Grove@1", true), ("Grove@1", "Grove@2", false),
            ("Lemon", "Lemon@10", true), ("Lemon", "Oranges@3", false),
            ("Lemon", "Lemon@0", false), ("Lemon", "Lemon@01", false),
            ("Lemon", "Lemon@1@2", false), ("Lemon", "Lemon@", false),
            ("Lemon", "Lemon@1\n", false), ("Lemon", "Lemon@+1", false),
            ("Lemon", "Lemon@١", false), ("Lemon", "Lemon@" + String(repeating: "9", count: 123), false)
        ] {
            let candidate = try? await setup.prepareSetup("/offer/" + offered, checkout: snapshot,
                action: requested.contains("@") ? .initialize : .save, value: requested)
            try check((candidate != nil) == valid, "Incorrect template matching for \(offered)")
        }
        try await connection(cli.executable.path)
        try await recovery(cli)
        let incompatible = try TerminalControl(cli: cli)
        defer { incompatible.close() }
        if (try? await incompatible.connectSetup(version: "harness stale")) != nil {
            throw ReaderError("Accepted a changed client.")
        }
        for phase in ["hello", "preview-terminal", "confirm", "workspace-inspect"] {
            let scratch = ProcessInfo.processInfo.environment["TMPDIR"].map { URL(fileURLWithPath: $0) }
            let directory = (scratch ?? FileManager.default.temporaryDirectory).appendingPathComponent(UUID().uuidString)
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            defer { try? FileManager.default.removeItem(at: directory) }
            try Data(phase.utf8).write(to: directory.appendingPathComponent("hold"))
            let cli = try CLI(path: CommandLine.arguments[0], stateHome: directory.path)
            let gone = try TerminalControl(cli: cli)
            defer { gone.close() }
            let pending = Task {
                if phase == "workspace-inspect" {
                    try await gone.connectSetup(version: "harness fixture")
                    _ = try await gone.inspectCheckout(folder)
                    return
                }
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

    @MainActor static func connection(_ path: String) async throws {
        final class Editor: ConnectionEditor {
            var enteredPath: String?
            func replacePath(_ value: String) { enteredPath = value }
        }

        let draft = ConnectionDraft(path: path, state: "")
        let binary = Editor(), state = Editor()
        draft.executableEditor = binary
        draft.stateEditor = state
        draft.choose(executable: path)
        draft.choose(state: "")
        let files = FileManager.default
        let scratch = ProcessInfo.processInfo.environment["TMPDIR"].map { URL(fileURLWithPath: $0) }
        let root = (scratch ?? files.temporaryDirectory).appendingPathComponent(UUID().uuidString)
        let folder = root.appendingPathComponent("workspace")
        try files.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? files.removeItem(at: root) }

        func settle() async throws {
            let deadline = ContinuousClock.now + .seconds(8)
            while draft.checking {
                try check(ContinuousClock.now < deadline, "Connection check did not finish.")
                try await Task.sleep(for: .milliseconds(10))
            }
        }

        func verified() async throws -> UUID {
            draft.checkClient()
            try await settle()
            guard let id = draft.verified?.id else { throw ReaderError("Missing connection verification.") }
            return id
        }

        // Native values can change without a corresponding editing notification.
        for (field, replacement) in [(state, folder.path), (binary, root.appendingPathComponent("missing").path)] {
            let id = try await verified()
            field.replacePath(replacement)
            try check(draft.connect(id) == nil && draft.verified == nil, "Used a stale verification.")
            if field === binary {
                draft.checkClient()
                try await settle()
                try check(draft.verified == nil && draft.failure != nil, "Accepted a missing executable.")
                draft.choose(executable: path)
            } else {
                let fresh = try await verified()
                try check(draft.connect(id) == nil, "Old confirmation consumed a fresh result.")
                let result = draft.connect(fresh)
                try check(result != nil && result?.client.stateHome == physicalDirectory(folder),
                          "Connected to a different state directory.")
                try check(draft.connect(fresh) == nil, "Reused a connection confirmation.")
                draft.choose(state: "")
            }
        }

        state.replacePath(folder.path)
        draft.checkClient()
        try check(!draft.checking && draft.failure != nil, "A stale check started.")
        draft.choose(state: nil)
        draft.checkClient()
        try check(!draft.checking && draft.invalidDirectory, "Invalid folder selected the default.")
        draft.choose(state: "")
        let first = try await verified()
        state.enteredPath = nil
        try check(draft.connect(first) == nil, "Uncommitted edit was ignored.")
        draft.choose(state: "")
        let second = try await verified()
        draft.edit(executable: path + "-changed")
        draft.edit(executable: path)
        try check(draft.connect(second) == nil, "Restoring the old spelling restored confirmation.")
        draft.choose(state: folder.path)
        let third = try await verified()
        try files.moveItem(at: folder, to: root.appendingPathComponent("original"))
        try files.createDirectory(at: folder, withIntermediateDirectories: false)
        try check(draft.connect(third) == nil, "State directory replacement was ignored.")

        let signal = folder.appendingPathComponent("entered")
        try Data().write(to: folder.appendingPathComponent("delay"))
        draft.checkClient()
        let end = ContinuousClock.now + .seconds(8)
        while !files.fileExists(atPath: signal.path) {
            try check(ContinuousClock.now < end && draft.checking, "Missing delayed reply.")
            try await Task.sleep(for: .milliseconds(10))
        }
        draft.choose(state: "")
        try check(!draft.checking && draft.verified == nil, "Browse kept an obsolete check.")
        try files.removeItem(at: folder.appendingPathComponent("delay"))
        let last = try await verified()
        try check(draft.verified?.id == last && draft.verified?.client.stateHome == nil, "Wrong default.")
        draft.cancel()
        try check(draft.connect(last) == nil, "Canceled verification remained usable.")
        let clientField = ConnectionPathField(draft: draft, isState: false)
        let stateField = ConnectionPathField(draft: draft, isState: true)
        defer { withExtendedLifetime((clientField, stateField)) {} }
        let original = try await verified()
        stateField.setAccessibilityValue(folder.path)
        try check(stateField.enteredPath == folder.path && draft.verified == nil && draft.connect(original) == nil,
                  "Unfocused state edit retained Connect.")
        let newState = try await verified()
        let missing = root.appendingPathComponent("missing").path
        clientField.setAccessibilityValue(missing)
        try check(clientField.enteredPath == missing && draft.verified == nil && draft.connect(newState) == nil,
                  "Unfocused executable edit retained Connect.")
        draft.checkClient()
        try await settle()
        try check(draft.verified == nil && draft.failure != nil, "Checked the previous executable.")
        clientField.setAccessibilityValue(path)
        stateField.setAccessibilityValue("")
        let restored = try await verified()
        try check(draft.connect(restored)?.id == restored, "Fresh accessible input could not connect.")
        print("Passed both connection fields, missed edits, invalid and default, replacement, cancellation and fresh confirmation.")
    }

    @MainActor static func recovery(_ cli: CLI) async throws {
        func settle(_ session: SetupSession) async throws {
            let end = ContinuousClock.now + .seconds(10)
            while session.progress != nil {
                try check(ContinuousClock.now < end, "Timed out waiting for setup")
                try await Task.sleep(for: .milliseconds(10))
            }
        }
        let version = "harness fixture"
        // Exercise the picker conversion itself. A literal physical path here
        // would bypass Foundation's handling of temporary directory aliases.
        let files = FileManager.default
        let base = ProcessInfo.processInfo.environment["TMPDIR"].map { URL(fileURLWithPath: $0) }
        let scratch = (base ?? files.temporaryDirectory).appendingPathComponent(UUID().uuidString)
        let checkout = scratch.appendingPathComponent("Selected worktree")
        let link = scratch.appendingPathComponent("Shortcut")
        try files.createDirectory(at: checkout, withIntermediateDirectories: true)
        defer { try? files.removeItem(at: scratch) }
        try files.createSymbolicLink(at: link, withDestinationURL: checkout)
        guard let physical = physicalDirectory(checkout) else { throw ReaderError("Missing test checkout") }
        try check(physicalDirectory(link) == physical, "Shortcut did not resolve to the selected checkout.")
        let selected = SetupSession()
        selected.choose(directory: link, cli: cli, version: version)
        try await settle(selected)
        try check(selected.folder == physical && selected.snapshot != nil, "Wrong picker destination.")
        selected.preview(cli, version, action: .initialize, value: "small-team")
        try await settle(selected)
        try check(selected.review != nil, "Picker failed to reach review.")
        try files.removeItem(at: checkout)
        selected.choose(directory: link, cli: cli, version: version)
        selected.confirm(on: SetupDestination(client: cli, version: version))
        try check(selected.folder.isEmpty && selected.snapshot == nil && selected.lastRead == nil
                  && selected.review == nil && selected.progress == nil && selected.unresolved == nil
                  && selected.message != nil, "Missing selection left a usable review.")
        try check(physicalDirectory(nil) == nil && physicalDirectory(cli.executable) == nil,
                  "Accepted a missing or non-directory selection.")
        #if os(macOS)
        let temporary = URL(fileURLWithPath: "/tmp", isDirectory: true)
        try check(physicalDirectory(temporary) == "/private/tmp", "Lost the physical temporary directory.")
        #endif
        for name in ["refused", "wrongTicket", "wrongOwner", "generic", "missing", "pending", "lost"] {
            let session = SetupSession()
            let path = "/trial/" + name
            session.choose(path, cli: cli, version: version)
            try await settle(session)
            session.preview(cli, version, action: .initialize, value: "small-team")
            try await settle(session)
            guard let plan = session.review else { throw ReaderError("Expected a review") }
            session.confirm(on: SetupDestination(client: cli, version: version))
            session.confirm(on: SetupDestination(client: cli, version: version))
            try await settle(session)
            try check(session.lastRead == nil && session.review == nil, "Reused a stale review")
            if name == "refused" {
                try check(session.unresolved == nil, "Refused setup stuck")
                session.inspect(cli, version)
                try await settle(session)
                session.preview(cli, version, action: .initialize, value: "small-team")
                try await settle(session)
                try check(session.review != nil, "Could not review after refusal")
            } else {
                session.dismissSheet()
                session.choose(directory: link, cli: cli, version: version)
                session.choose("/different", cli: cli, version: version)
                let other = try CLI(path: CommandLine.arguments[0], stateHome: "/different")
                session.inspect(other, version)
                try check(session.progress == nil && session.folder == path && session.recovery?.client == cli
                          && session.unresolved?.ticket == plan.ticket, "Changed pending target")
                let pinned = session.destination(connected: other, version: version)
                try check(pinned?.client == cli, "Receipt left the original connection")
                session.inspect(cli, version)
                try await settle(session)
                try check((session.unresolved == nil) == (name == "lost"), "Incorrect reconciliation for \(name)")
                if name == "lost" {
                    try check(session.recovered != nil && session.snapshot == nil && session.folder.isEmpty
                              && session.lastRead == nil, "Receipt acted as checkout inspection")
                    for selected in [cli, other] {
                        try check(session.destination(connected: selected, version: version) == nil,
                                  "Recovery sheet authorized a new setup")
                        session.choose("/new", cli: selected, version: version)
                        try check(session.folder.isEmpty && session.progress == nil, "Reused recovery sheet")
                    }
                    session.dismissSheet()
                    try check(session.destination(connected: nil, version: version) == nil, "Reused offline client")
                    for selected in [cli, other] {
                        let next = session.destination(connected: selected, version: version)
                        try check(next?.client == selected, "Selected the wrong connection")
                    }
                    session.choose("/fail-inspect", cli: other, version: version)
                    try await settle(session)
                    try check(session.snapshot == nil && session.unresolved == nil && session.lastRead == nil,
                              "Failed inspection restored old setup")
                    session.choose("/new", cli: other, version: version)
                    try await settle(session)
                    session.preview(other, version, action: .initialize, value: "small-team")
                    try await settle(session)
                    try check(session.review != nil, "Expected a new review")
                    session.confirm(on: SetupDestination(client: cli, version: version))
                    try check(session.review == nil && session.snapshot == nil && session.progress == nil,
                              "Confirmed for the wrong destination")
                } else {
                    session.dismissSheet()
                    try check(session.destination(connected: nil, version: version)?.client == cli
                              && session.unresolved?.ticket == plan.ticket, "Dropped an uncertain ticket")
                }
            }
            session.cancel()
        }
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
            let path = q["path"] as? String ?? ""
            switch op {
            case "hello":
                result = ["protocol": 1, "cli_version": "fixture", "terminal_actions": ["launch", "reattach"]]
                result["workspace_protocol"] = 1
            case "workspace-inspect":
                if path == "/fail-inspect" { return }
                result = ["identity": String(repeating: "a", count: 64), "initialized": false,
                          "trusted": false, "templates": ["small-team"]]
            case "workspace-preview":
                result = ["identity": q["identity"]!, "action": q["action"]!, "value": q["value"]!,
                          "ticket": String(repeating: "b", count: 32), "reference": "small-team",
                          "assets": ["team.toml"], "roles": ["engine"], "trusted": false]
                if path.hasPrefix("/offer/") { result["reference"] = String(path.dropFirst(7)) }
            case "workspace-apply", "workspace-receipt":
                if path.hasPrefix("/trial/") {
                    if op == "workspace-apply" {
                        if ["/trial/lost", "/trial/missing", "/trial/pending"].contains(path) { return }
                        var error: [String: Any] = ["category": "conflict", "message": "Refresh",
                                                   "ticket": q["ticket"]!, "identity": q["identity"]!]
                        if path != "/trial/generic" { error["intent"] = "not_started" }
                        if path == "/trial/wrongTicket" { error["ticket"] = "other" }
                        if path == "/trial/wrongOwner" { error["identity"] = "other" }
                        let refusal: [String: Any] = ["schema": 1, "id": id, "op": op, "ok": false, "error": error]
                        var frame = try JSONSerialization.data(withJSONObject: refusal)
                        frame.append(10)
                        FileHandle.standardOutput.write(frame)
                        continue
                    }
                    if path == "/trial/missing" { return }
                    result = ["identity": q["identity"]!, "ticket": q["ticket"]!, "action": "initialize",
                              "state": path == "/trial/lost" ? "applied" : "pending"]
                    break
                }
                result = ["identity": op == "workspace-apply" ? q["identity"]! : "other",
                          "ticket": q["ticket"]!, "action": "initialize", "state": "applied"]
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
