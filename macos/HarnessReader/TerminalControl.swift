import Darwin
import Foundation

enum LaunchAccess: String {
    case inherited = "default"
    case readOnly = "read-only"
    case workspaceWrite = "workspace-write"
    case operatorControlled = "operator-controlled"

    func accepts(_ proposal: TerminalProposal) -> Bool {
        guard proposal.action == "launch" else { return self == .inherited || self == .readOnly }
        if self == .inherited { return proposal.provider == nil || proposal.provider == "codex" }
        guard proposal.access == rawValue else { return false }
        switch self {
        case .operatorControlled: return proposal.provider == "qwen" || proposal.provider == "claude"
        case .inherited, .readOnly, .workspaceWrite: return proposal.provider == nil || proposal.provider == "codex"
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
    var launch_name: String? = nil
    var wait_summary: String? = nil
    var seat_https_hosts: String? = nil
    var root_permission: String? = nil
    var saved_launch_default: String? = nil
}

struct FamilyRefresh: Decodable {
    let identity: NamePreview.Proposal.Identity
    let phase, name, description: String
    let review, confirmation, operation: String?
    let cancellable: Bool?
}

struct NamePreview: Decodable {
    struct Proposal: Decodable {
        struct Identity: Decodable { let deployment, worktree_key, alias, checkout, provider: String }
        let identity: Identity
        let name, destination, action: String
        let settings: [String:String?]
    }
    let ticket: String
    let proposal: Proposal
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

struct RepositoryDefault: Decodable {
    let mode: String
    let domains: [String]
}
struct RepositoryAccessView: Decodable {
    let deployment, worktree_key, worktree, seat, scope, git_limits, authentication, remote_authorization: String
    let revision: Int
    let next_launch: RepositoryDefault?
    let operator_summary: String
    let operator_details: [String]
}
struct RepositoryAccessPreview: Decodable {
    struct Proposal: Decodable {
        let before: RepositoryAccessView
        let after: RepositoryDefault?
    }
    let ticket: String
    let proposal: Proposal
}

struct DomainActor: Decodable {
    let actor, role, status: String
    let effective_revision, last_verified_revision: Int?
    let retained_after_removal: [String]?
    let worker_build, observation_build: CodexBuild?
}

struct DomainView: Decodable {
    let deployment, worktree_key, team, worktree, scope: String
    let revision: Int
    let domains, project_rule_files: [String]
    let actors: [DomainActor]
    let add, remove, pending_actors: [String]?
}

struct DomainPreview: Decodable {
    let ticket: String
    let proposal: DomainView
}

struct DomainReceipt: Decodable {
    let state: String
    let revision: Int
}

private struct Hello: Decodable {
    let proto: Int
    let cli_version: String
    let workspace_protocol: Int?
    let network_domains: Bool?
    let terminal_actions: [String]
    let reason: String?
    enum CodingKeys: String, CodingKey { case proto = "protocol", cli_version, terminal_actions, reason, network_domains, workspace_protocol }
}

private struct ControlReply<T: Decodable>: Decodable {
    struct Failure: Decodable {
        let category, message: String
        let intent, ticket, identity: String?
    }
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
    private var domainControl = false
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
        try cli.verifyClient()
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
            if op == "workspace-apply", failure.category == "conflict", failure.intent == "not_started",
               let ticket = failure.ticket, let identity = failure.identity,
               ticket == fields["ticket"], identity == fields["identity"] {
                throw SetupRefusal(message: String(failure.message.prefix(500)))
            }
            throw ReaderError(String(failure.message.prefix(500)))
        }
        close()
        throw ReaderError("The selected CLI returned an invalid control reply.")
    }

    func connect(version: String, forDomains: Bool = false) throws {
        let hello: Hello = try exchange("hello")
        guard hello.proto == 1, "harness " + hello.cli_version == version,
              Set(hello.terminal_actions).isSubset(of: ["launch", "reattach", "resume"]) else {
            throw ReaderError("This CLI does not support terminal control protocol 1.")
        }
        domainControl = hello.network_domains == true
        if forDomains {
            guard domainControl else { throw ReaderError("Network domains are unavailable with this CLI.") }
            return
        }
        actions = Set(hello.terminal_actions)
        guard !actions.isEmpty else { throw ReaderError(hello.reason ?? "Terminal controls are unavailable on this host.") }
    }

    func familyRefresh(_ target: [String:String], name: String, action: String, ticket: String?) throws -> FamilyRefresh {
        var fields = target
        fields["name"] = name
        fields["action"] = action
        fields["ticket"] = ticket
        let result: FamilyRefresh = try exchange("team-refresh", fields)
        let i = result.identity
        guard i.deployment == target["deployment"], i.worktree_key == target["worktree_key"],
              i.alias == target["seat"], result.name == name.lowercased() else {
            throw ReaderError("The named seat changed. Select the original in Teams.")
        }
        return result
    }

    func previewName(_ target: [String:String], action: String, name: String, new: String) throws -> NamePreview {
        var fields = target
        fields["action"] = action
        fields["name"] = name
        if action == "rename" { fields["new"] = new }
        let result: NamePreview = try exchange("preview-name", fields)
        let p = result.proposal, i = p.identity
        guard i.deployment == target["deployment"], i.worktree_key == target["worktree_key"],
              i.alias == target["seat"], p.name == name.lowercased(), p.action == action,
              p.destination == (action == "rename" ? new : name).lowercased(), !result.ticket.isEmpty else {
            throw ReaderError("The shortcut preview changed. Refresh Teams.")
        }
        return result
    }

    func applyName(_ target: [String:String], ticket: String) throws -> DomainReceipt {
        var fields = target
        fields["ticket"] = ticket
        return try exchange("apply-name", fields)
    }

    func seatAccess(_ target: [String:String]) throws -> RepositoryAccessView {
        let view: RepositoryAccessView = try exchange("seat-access", target)
        guard view.deployment == target["deployment"], view.worktree_key == target["worktree_key"], view.seat == target["seat"] else { throw ReaderError("Seat access target changed.") }
        return view
    }

    func previewAccess(_ target: [String:String], mode: String, git: Bool, api: Bool) throws -> RepositoryAccessPreview {
        var fields = target
        fields["mode"] = mode
        fields["github_git"] = git ? "on" : "off"
        fields["github_api"] = api ? "on" : "off"
        let preview: RepositoryAccessPreview = try exchange("preview-access", fields)
        let before = preview.proposal.before
        guard before.deployment == target["deployment"], before.worktree_key == target["worktree_key"], before.seat == target["seat"] else { throw ReaderError("Seat access preview target changed.") }
        return preview
    }

    func finishAccess(_ target: [String:String], ticket: String, cancel: Bool) throws -> DomainReceipt {
        var fields = target
        fields["ticket"] = ticket
        return try exchange(cancel ? "cancel-access" : "apply-access", fields)
    }

    func domainList(_ deployment: String, _ key: String) throws -> DomainView {
        guard domainControl else { throw ReaderError("The selected CLI does not support network domains.") }
        let view: DomainView = try exchange("list-domains", ["deployment": deployment, "worktree_key": key])
        guard view.deployment == deployment, view.worktree_key == key else { throw ReaderError("Domain target changed.") }
        return view
    }

    func domainPreview(_ deployment: String, _ key: String, _ action: String, _ hostname: String) throws -> DomainPreview {
        let preview: DomainPreview = try exchange("preview-domains", ["deployment": deployment, "worktree_key": key, "action": action, "hostname": hostname])
        guard preview.proposal.deployment == deployment, preview.proposal.worktree_key == key else { throw ReaderError("Domain preview target changed.") }
        return preview
    }

    func finishDomains(_ preview: DomainPreview, cancel: Bool) throws -> DomainReceipt {
        try exchange(cancel ? "cancel-domains" : "confirm-domains", ["deployment": preview.proposal.deployment, "worktree_key": preview.proposal.worktree_key, "ticket": preview.ticket])
    }

    func preview(deployment: String, key: String, seat: String, access: LaunchAccess) throws -> TerminalPreview {
        var fields = ["deployment": deployment, "worktree_key": key, "seat": seat]
        // An omitted option lets the CLI select reattach/resume with the original access.
        if access != .inherited { fields["access"] = access.rawValue }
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

struct SetupRefusal: Error {
    let message: String
}

enum SetupAction: String, Decodable, Sendable { case initialize, save }
struct SetupReceipt: Decodable, Sendable {
    enum State: String, Decodable { case pending, applied }
    let identity, ticket: String
    let action: SetupAction
    let state: State
}
struct Checkout: Decodable, Sendable {
    let identity: String
    let initialized, trusted: Bool
    let templates: [String]
    let templates_limited, templates_full: Bool?
    let latest: SetupReceipt?
}
struct SetupReview: Decodable, Sendable {
    let identity, ticket, value, reference: String
    let action: SetupAction
    let trusted: Bool
    let assets, roles: [String]
}

extension TerminalControl {
    func connectSetup(version: String) throws {
        let hello: Hello = try exchange("hello")
        guard hello.proto == 1, hello.workspace_protocol == 1,
              "harness " + hello.cli_version == version else {
            throw ReaderError("Setup needs workspace protocol 1. Choose a compatible build in Connection.")
        }
    }

    private static func canonical(_ reference: String) -> Bool {
        reference.utf8.count <= 128 &&
            reference.wholeMatch(of: /[A-Za-z0-9][A-Za-z0-9_-]*@[1-9][0-9]*/) != nil
    }

    func inspectCheckout(_ path: String) throws -> Checkout {
        let value: Checkout = try exchange("workspace-inspect", ["path":path])
        guard value.identity.count == 64, !value.templates.isEmpty,
              value.templates.count <= 259, Set(value.templates).count == value.templates.count,
              value.templates.allSatisfy({ Self.canonical($0) || $0.wholeMatch(of: /[A-Za-z0-9_-]{1,128}/) != nil }),
              value.latest.map({ $0.identity == value.identity && $0.ticket.count == 32 }) ?? true else {
            throw ReaderError("The checkout response is incomplete.")
        }
        return value
    }

    func prepareSetup(_ path: String, checkout: Checkout, action: SetupAction, value: String) throws -> SetupReview {
        let view: SetupReview = try exchange("workspace-preview", [
            "path":path, "identity":checkout.identity, "action":action.rawValue, "value":value])
        let matches = action == .initialize
            ? view.reference.utf8.elementsEqual(value.utf8) && view.reference.utf8.count <= 128 &&
                (Self.canonical(value) || (checkout.templates.contains(value) && !value.contains("@")))
            : Self.canonical(view.reference) && view.reference.utf8.starts(with: (value + "@").utf8)
        guard view.identity == checkout.identity, view.action == action, view.value.utf8.elementsEqual(value.utf8),
              view.trusted == checkout.trusted, view.ticket.wholeMatch(of: /[a-f0-9]{32}/) != nil, matches,
              view.assets.count <= 128, view.roles.count <= 128 else {
            throw ReaderError("Setup details changed. Refresh the checkout.")
        }
        return view
    }

    func finishSetup(_ path: String, review: SetupReview, readOnly: Bool) throws -> SetupReceipt {
        let result: SetupReceipt = try exchange(readOnly ? "workspace-receipt" : "workspace-apply",
            ["path":path, "identity":review.identity, "ticket":review.ticket])
        guard result.identity == review.identity, result.action == review.action,
              result.ticket == review.ticket else {
            throw ReaderError("The receipt belongs to a different review.")
        }
        return result
    }
}
