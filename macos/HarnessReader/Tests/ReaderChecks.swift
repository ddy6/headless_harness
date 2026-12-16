import Darwin
import Foundation

private struct FixtureTree {
    let leader: pid_t
    let descendant: pid_t
    let group: pid_t

    static func ready(in directory: URL, name: String) async throws -> Self {
        let file = directory.appendingPathComponent(name + ".pids")
        let deadline = ContinuousClock.now + .seconds(2)
        while ContinuousClock.now < deadline {
            if let contents = try? String(contentsOf: file, encoding: .utf8) {
                let values = contents.split(separator: " ").compactMap { pid_t($0) }
                guard values.count == 3, values.allSatisfy({ $0 > 1 }), values[0] != values[1] else {
                    throw ReaderError("Invalid fixture process identities.")
                }
                let tree = Self(leader: values[0], descendant: values[1], group: values[2])
                try ReaderChecks.require(getpgid(tree.descendant) == tree.group,
                                         "\(name) descendant inherited the CLI group")
                return tree
            }
            try await Task.sleep(for: .milliseconds(10))
        }
        throw ReaderError("Process fixture did not start: \(name)")
    }

    func requireGone(_ context: String) async throws {
        func gone(_ pid: pid_t) -> Bool { kill(pid, 0) == -1 && errno == ESRCH }
        let deadline = ContinuousClock.now + .seconds(2)
        while ContinuousClock.now < deadline {
            if gone(leader) && gone(descendant) { return }
            try await Task.sleep(for: .milliseconds(10))
        }
        try ReaderChecks.require(gone(leader), "\(context) reaped the CLI leader")
        try ReaderChecks.require(gone(descendant), "\(context) stopped the CLI descendant")
    }

    func cleanup() {
        for pid in [descendant, leader] where getpgid(pid) == group { _ = kill(pid, SIGKILL) }
    }
}

// This executable doubles as a disposable CLI for process and protocol checks.
@main
struct ReaderChecks {
    static func require(_ value: Bool, _ message: String) throws {
        if !value { throw ReaderError("Check failed: \(message)") }
    }

    static func rejects(_ message: String, _ check: @Sendable () async throws -> Void) async throws {
        do { try await check() }
        catch {
            try require(error.localizedDescription.contains(message), error.localizedDescription)
            return
        }
        throw ReaderError("Expected failure: \(message)")
    }

    static func main() async throws {
        let args = Array(CommandLine.arguments.dropFirst())
        if args.first != "check" { try fixture(args); return }
        let scratch = ProcessInfo.processInfo.environment["TMPDIR"].map { URL(fileURLWithPath: $0) }
        let temp = (scratch ?? FileManager.default.temporaryDirectory).appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: temp, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: temp) }
        let cli = try CLI(path: CommandLine.arguments[0], stateHome: temp.path)
        let inventory = try await cli.inventory()
        try require(inventory.teams.count == 2 && inventory.teams[1].counts == nil, "unavailable row")
        try require(inventory.teams[0].name == inventory.teams[1].name, "same-name teams")
        let labels = inventory.teams.map { $0.menuTitle(in: inventory.teams) }
        try require(labels == ["same · one", "same · two"], "duplicate team labels retain deployment identity")
        try checkSeatIdentities()
        let executable = temp.appendingPathComponent("selected")
        try FileManager.default.copyItem(at: cli.executable, to: executable)
        let pinned = try CLI(path: executable.path, stateHome: temp.path)
        try Data("replacement".utf8).write(to: executable, options: .atomic)
        try await rejects("changed") { _ = try await pinned.version() }
        try require(try await cli.version() == "harness 0.0.4.dev26", "version")
        let seat = "past-seat"
        let retained = try await cli.usage(deployment: "one", seat: seat)
        try require(!retained.usage.enabled && retained.usage.totals.child.totalTokens == 11, "retained usage")
        try require(retained.usage.timing.summary.tokens_per_hour == nil, "nullable rate")
        try require(retained.usage.timing.days["2026-01-01"]?.active_seconds == 1.5, "UTC daily timing")
        try await rejects("Unavailable") { _ = try await cli.usage(deployment: "two", seat: nil) }
        try await rejects("incompatible") { _ = try await cli.usage(deployment: "future", seat: nil) }
        try await rejects("refresh time") { _ = try await cli.usage(deployment: "invalid-time", seat: nil) }
        try await rejects("absolute path") { _ = try CLI(path: "relative", stateHome: temp.path) }
        try await rejects("did not match") { _ = try await cli.usage(deployment: "wrong-id", seat: nil) }
        try await rejects("did not match") { _ = try await cli.usage(deployment: "wrong-seat", seat: seat) }
        try await rejects("size limit") { _ = try await cli.run(["flood"], byteLimit: 8192) }
        try await checkTimeoutAndCancellation(cli, temp: temp)
        let replacement = try await cli.usage(deployment: "one", seat: nil)
        try require(replacement.deployment == "one" && replacement.usage.seat == nil, "replacement selection")
        if args.count == 4 || args.count == 5 {
            let live = try CLI(path: args[1], stateHome: args[2])
            let rows = try await live.inventory()
            try require(rows.teams.contains { $0.id == args[3] }, "installed Teams fixture")
            for filter in [nil, "engine"] as [String?] {
                let result = try await live.usage(deployment: args[3], seat: filter)
                try require(!result.usage.enabled && result.usage.coverage.threads == 0, "installed empty report")
            }
            if args.count == 5 {
                let previous = try CLI(path: args[4], stateHome: args[2])
                _ = try await previous.inventory()
                try await rejects("compatible build") {
                    _ = try await previous.usage(deployment: args[3], seat: nil)
                }
            }
        }
        try await checkShutdown(cli, temp: temp)
        print("Reader protocol, bounds, independent reads and process tree cleanup checks passed.")
    }

    static func checkSeatIdentities() throws {
        let rows = Data(#"""
            [
              {"alias":"build","status":"unknown","bound":false,"configured":true,"fork":false},
              {"alias":"build","status":"retired","lineage":"past-1","bound":false,"configured":false,"fork":false},
              {"alias":"build","status":"retired","lineage":"past-2","bound":false,"configured":false,"fork":false},
              {"alias":"build","status":"unlaunched","role":"engineer","bound":false,"configured":true,"fork":false}
            ]
            """#.utf8)
        let seats = try JSONDecoder().decode([Seat].self, from: rows)
        try require(Set(seats.prefix(3).map(\.id)).count == 3, "reused alias has distinct selectable rows")
        try require(seats[0].id == seats[3].id, "a role or status update preserves selection")
        try require(seats[0].role == nil && seats[3].role == "engineer", "only reported roles are displayed")
    }

    static func checkTimeoutAndCancellation(_ cli: CLI, temp: URL) async throws {
        let timedStart = ContinuousClock.now
        let timed = Task { try await cli.run(["hold-tree", "timeout"], timeout: .milliseconds(1500)) }
        defer { timed.cancel() }
        let timedTree = try await FixtureTree.ready(in: temp, name: "timeout")
        defer { timedTree.cleanup() }
        try await rejects("timed out") { _ = try await timed.value }
        try await timedTree.requireGone("timeout with the leader already exited")
        try require(ContinuousClock.now - timedStart < .seconds(4), "timeout stopped the tree promptly")

        let old = Task { try await cli.run(["hold-tree", "cancel"]) }
        defer { old.cancel() }
        let oldTree = try await FixtureTree.ready(in: temp, name: "cancel")
        defer { oldTree.cleanup() }
        let independent = Task { try await cli.run(["hold-tree", "independent"]) }
        defer { independent.cancel() }
        let independentTree = try await FixtureTree.ready(in: temp, name: "independent")
        defer { independentTree.cleanup() }
        let cancelledAt = ContinuousClock.now
        old.cancel()
        do { _ = try await old.value; throw ReaderError("Cancelled selection delivered output") }
        catch is CancellationError {}
        try await oldTree.requireGone("cancellation")
        try require(ContinuousClock.now - cancelledAt < .seconds(3), "cancellation stopped the tree promptly")
        try require(kill(independentTree.leader, 0) == 0 && kill(independentTree.descendant, 0) == 0,
                    "unrelated read and its descendant survived cancellation")
        try Data().write(to: temp.appendingPathComponent("release-independent"))
        let (data, status) = try await independent.value
        try require(status == 0 && String(decoding: data, as: UTF8.self) == "Independent read finished\n",
                    "unrelated read completed normally")
        try await independentTree.requireGone("successful concurrent read")
    }

    static func checkShutdown(_ cli: CLI, temp: URL) async throws {
        let pending = Task { try await cli.run(["hold-tree", "shutdown"]) }
        defer { pending.cancel() }
        let tree = try await FixtureTree.ready(in: temp, name: "shutdown")
        defer { tree.cleanup() }
        let shutdownAt = ContinuousClock.now
        ReadProcesses.shared.shutDown()
        try await tree.requireGone("app shutdown")
        try require(ContinuousClock.now - shutdownAt < .seconds(3), "shutdown stopped the tree promptly")
        do {
            let (_, status) = try await pending.value
            try require(status != 0, "shutdown interrupted the active read")
        } catch is CancellationError {}
        do { _ = try await cli.version(); throw ReaderError("Read started after app shutdown") }
        catch is CancellationError {}
    }

    static func holdTree(_ name: String) throws {
        guard let state = ProcessInfo.processInfo.environment["XDG_STATE_HOME"],
              ["timeout", "cancel", "independent", "shutdown"].contains(name) else { exit(8) }
        let directory = URL(fileURLWithPath: state, isDirectory: true)
        // Default spawn attributes inherit the group and stdout, as Harness's Git subprocess does.
        var args = [strdup("/bin/sleep"), strdup("8"), nil]
        defer { args.forEach { free($0) } }
        var environment: [UnsafeMutablePointer<CChar>?] = [nil]
        var child: pid_t = 0
        let result = args.withUnsafeMutableBufferPointer {
            posix_spawn(&child, "/bin/sleep", nil, nil, $0.baseAddress!, &environment)
        }
        guard result == 0 else { throw ReaderError("Could not spawn fixture descendant: \(result)") }
        let identities = [getpid(), child, getpgrp()].map { String($0) }.joined(separator: " ")
        let pending = directory.appendingPathComponent(name + ".pending")
        try Data(identities.utf8).write(to: pending)
        try FileManager.default.moveItem(at: pending, to: directory.appendingPathComponent(name + ".pids"))
        if name == "timeout" { return }
        if name == "independent" {
            let release = directory.appendingPathComponent("release-independent")
            let deadline = ContinuousClock.now + .seconds(6)
            while ContinuousClock.now < deadline {
                if FileManager.default.fileExists(atPath: release.path) {
                    _ = kill(child, SIGKILL)
                    print("Independent read finished")
                    break
                }
                usleep(10_000)
            }
        }
        while waitpid(child, nil, 0) == -1 && errno == EINTR {}
    }

    static func fixture(_ args: [String]) throws {
        if args == ["--version"] { print("harness 0.0.4.dev26"); return }
        if args == ["flood"] { FileHandle.standardOutput.write(Data(repeating: 65, count: 16384)); return }
        if args.count == 2, args[0] == "hold-tree" { try holdTree(args[1]); return }
        func emit(_ json: [String: Any]) throws {
            FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject: json))
        }
        let now = "2026-01-01T00:00:00+00:00"
        var header: [String: Any] = ["schema": 1, "ok": true, "category": "ok", "command": "teams"]
        if args == ["teams", "--json"] {
            let rows: [[String: Any]] = ["one","two"].map { id in
                ["deployment": id, "repository": "same", "name": "same", "seats": [],
                 "coverage": id == "one" ? "partial" : "unavailable"]
            }
            header["teams"] = ["refreshed_at": now, "teams": rows] as [String: Any]
            try emit(header)
            return
        }
        guard args.starts(with: ["teams", "usage", "--deployment"]), args.last == "--json",
              args.count == 5 || (args.count == 7 && args[4] == "--seat") else { exit(8) }
        let id = args[3]
        header["command"] = "teams usage"
        if id == "two" {
            header["ok"] = false
            header["category"] = "unavailable"
            try emit(header)
            exit(4)
        }
        let counts = Dictionary(uniqueKeysWithValues: [
            "inputTokens", "cachedInputTokens", "cacheWriteInputTokens", "outputTokens",
            "reasoningOutputTokens", "totalTokens"
        ].map { ($0, 11) })
        let day: [String: Any] = ["active_seconds": 1.5, "connected_seconds": 2, "inclusive_tokens": 0,
                                  "clock_gaps": 0, "token_samples": 0, "tokens_per_hour": NSNull()]
        var timing = day
        timing["denominator"] = "managed-root-hours"
        timing["days"] = ["2026-01-01": day]
        let usage: [String: Any] = [
            "schema": 1, "seat": (args.count == 7 && id != "wrong-seat") ? args[5] as Any : NSNull(),
            "retention_days": 30, "enabled": false, "coverage_mode": "observed-only",
            "coverage": ["threads": 2, "counter_gaps": 1, "baseline_intervals": 1],
            "totals": ["root": counts, "child": counts], "timing": timing, "seats": [:]
        ]
        header["schema"] = id == "future" ? 2 : 1
        header["usage"] = usage
        header["deployment"] = id == "wrong-id" ? "other" : id
        header["refreshed_at"] = id == "invalid-time" ? "unknown" : now
        try emit(header)
    }
}
