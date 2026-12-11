import Darwin
import Foundation

enum LaunchAccess: String {
    case readOnly = "read-only"
    case workspaceWrite = "workspace-write"
    case operatorControlled = "operator-controlled"

    func accepts(_ proposal: TerminalProposal) -> Bool {
        guard proposal.action == "launch" else { return self == .readOnly }
        guard proposal.access == rawValue else { return false }
        switch self {
        case .operatorControlled: return proposal.provider == "qwen" || proposal.provider == "claude"
        case .readOnly, .workspaceWrite: return proposal.provider == nil || proposal.provider == "codex"
        }
    }
}

struct TerminalGeneration: Decodable, Equatable {
    let state: String
    let lineage, thread: String?
    let epoch: Int?
}

struct CodexBuild: Decodable, Equatable {
    let version, entry, entry_sha256: String?
}

struct TerminalProposal: Decodable, Equatable {
    let deployment, team, seat, worktree_key: String
    let configuration_worktree, target_worktree, action: String
    let provider, role, model, effort, access, graph_enrollment, graph_revision: String?
    let generation: TerminalGeneration
    let previous_generation: TerminalGeneration?
    var candidate_build: CodexBuild? = nil
    var fallback_build: CodexBuild? = nil
    var retained_reason: String? = nil
    var installed_build: CodexBuild? = nil
    var upgrade_deferred: Bool? = nil
    var running_build: CodexBuild? = nil
}

struct TerminalPreview: Decodable {
    let ticket: String
    let expires_in_seconds: Int
    let proposal: TerminalProposal
}

struct TerminalReceipt: Decodable {
    let state, message: String
    let category, receipt_reference: String?
    let proposal: TerminalProposal
}

private struct Hello: Decodable {
    let proto: Int
    let cli_version: String
    let terminal_actions: [String]
    let reason: String?
    enum CodingKeys: String, CodingKey { case proto = "protocol", cli_version, terminal_actions, reason }
}

private struct ControlReply<T: Decodable>: Decodable {
    struct Failure: Decodable { let category, message: String }
    let schema: Int
    let id, op: String
    let ok: Bool
    let result: T?
    let error: Failure?
}

// A connection owns exactly one helper. The actor serializes framing, and
// close() can interrupt an outstanding read from the window or app delegate.
actor TerminalControl {
    private let input, output: FileHandle
    private let process: UUID
    private var actions = Set<String>()
    private static let limit = 64 * 1024

    init(cli: CLI) throws {
        let stdin = Pipe(), stdout = Pipe()
        input = stdin.fileHandleForWriting
        output = stdout.fileHandleForReading
        guard fcntl(input.fileDescriptor, F_SETNOSIGPIPE, 1) == 0,
              fcntl(input.fileDescriptor, F_SETFL, O_NONBLOCK) == 0,
              fcntl(output.fileDescriptor, F_SETFL, O_NONBLOCK) == 0 else {
            throw ReaderError("Could not prepare the terminal control pipes.")
        }
        var env = ProcessInfo.processInfo.environment
        env["XDG_STATE_HOME"] = cli.stateHome
        // Finder commonly omits Homebrew. Preserve the user's search order.
        env["PATH"] = (env["PATH"] ?? "/usr/bin:/bin") + ":/opt/homebrew/bin:/usr/local/bin"
        process = try ReadProcesses.shared.start(executable: cli.executable.path,
            arguments: ["teams", "control", "--stdio"], environment: env,
            input: stdin.fileHandleForReading.fileDescriptor, output: stdout.fileHandleForWriting.fileDescriptor)
        try? stdin.fileHandleForReading.close()
        try? stdout.fileHandleForWriting.close()
    }

    deinit { ReadProcesses.shared.finish(process) }
    nonisolated func close() { ReadProcesses.shared.finish(process) }

    private func exchange<T: Decodable>(_ op: String, _ fields: [String: String] = [:]) throws -> T {
        let id = UUID().uuidString
        var request: [String: Any] = fields
        request["schema"] = 1
        request["id"] = id
        request["op"] = op
        var payload = try JSONSerialization.data(withJSONObject: request)
        payload.append(10)
        guard payload.count <= Self.limit else { throw ReaderError("Terminal request exceeds the size limit.") }
        let deadline = ContinuousClock.now + .seconds(12)
        func wait(_ fd: Int32, _ events: Int16) throws {
            try Task.checkCancellation()
            guard ContinuousClock.now < deadline else { throw ReaderError("Terminal control timed out.") }
            var p = pollfd(fd: fd, events: events, revents: 0)
            if poll(&p, 1, 50) < 0 && errno != EINTR { throw ReaderError("Terminal control disconnected.") }
        }
        let line: Data
        do {
            try payload.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) in
                var offset = 0
                while offset < bytes.count {
                    try wait(input.fileDescriptor, Int16(POLLOUT))
                    let n = write(input.fileDescriptor, bytes.baseAddress!.advanced(by: offset), bytes.count - offset)
                    if n > 0 { offset += n }
                    else if n == 0 || (errno != EINTR && errno != EAGAIN) { throw ReaderError("Terminal control disconnected.") }
                }
            }
            var data = Data()
            var buffer = [UInt8](repeating: 0, count: 4096)
            while true {
                try wait(output.fileDescriptor, Int16(POLLIN))
                let n = read(output.fileDescriptor, &buffer, buffer.count)
                if n < 0 && (errno == EAGAIN || errno == EINTR) { continue }
                guard n > 0 else { throw ReaderError("The selected CLI closed terminal control.") }
                data.append(contentsOf: buffer.prefix(n))
                guard data.count <= Self.limit else { throw ReaderError("Terminal control response exceeded the size limit.") }
                if let newline = data.firstIndex(of: 10) {
                    guard newline == data.count - 1 else { throw ReaderError("Unexpected terminal control output.") }
                    line = data.dropLast()
                    break
                }
            }
        } catch { close(); throw error }
        guard let reply = try? JSONDecoder().decode(ControlReply<T>.self, from: line),
              reply.schema == 1, reply.id == id, reply.op == op else {
            close()
            throw ReaderError("The terminal control reply did not match this request.")
        }
        if reply.ok, reply.error == nil, let value = reply.result { return value }
        if !reply.ok, reply.result == nil, let failure = reply.error,
           ["validation", "conflict", "unavailable", "unresolved"].contains(failure.category) {
            throw ReaderError(String(failure.message.prefix(500)))
        }
        close()
        throw ReaderError("The selected CLI returned an invalid control reply.")
    }

    func connect(version: String) throws {
        let hello: Hello = try exchange("hello")
        guard hello.proto == 1, "harness " + hello.cli_version == version,
              Set(hello.terminal_actions).isSubset(of: ["launch", "reattach", "resume"]) else {
            throw ReaderError("This CLI does not support terminal control protocol 1.")
        }
        actions = Set(hello.terminal_actions)
        guard !actions.isEmpty else { throw ReaderError(hello.reason ?? "Terminal controls are unavailable on this host.") }
    }

    func preview(deployment: String, key: String, seat: String, access: LaunchAccess) throws -> TerminalPreview {
        var fields = ["deployment": deployment, "worktree_key": key, "seat": seat]
        // An omitted option lets the CLI select reattach/resume with the original access.
        if access != .readOnly { fields["access"] = access.rawValue }
        let reply: TerminalPreview = try exchange("preview-terminal", fields)
        let p = reply.proposal
        guard !reply.ticket.isEmpty, (1...120).contains(reply.expires_in_seconds),
              p.deployment == deployment, p.worktree_key == key, p.seat == seat,
              actions.contains(p.action), access.accepts(p) else {
            throw ReaderError("The terminal preview did not match the selected seat or access.")
        }
        return reply
    }

    func confirm(_ preview: TerminalPreview) throws -> TerminalReceipt {
        let receipt: TerminalReceipt = try exchange("confirm", ["ticket": preview.ticket])
        guard receipt.proposal == preview.proposal,
              ["window_requested", "refused", "unresolved", "in_progress"].contains(receipt.state) else {
            throw ReaderError("The terminal receipt did not match the reviewed action.")
        }
        return receipt
    }
}
