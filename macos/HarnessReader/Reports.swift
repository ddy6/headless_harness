import Foundation

struct Header: Decodable {
    let schema: Int
    let ok: Bool
    let category: String
    let command, message: String?
}

struct TeamsResponse: Decodable { let teams: Inventory }

struct Inventory: Decodable {
    let refreshed_at: String
    let teams: [Team]
}

struct Configuration: Decodable { let key, path: String }

struct SeatIdentity: Hashable {
    let alias: String
    let lineage, worktree: String?
    let configured: Bool
}

struct Seat: Decodable, Identifiable {
    struct ConnectedBuilds: Decodable { let summary: String }
    struct StartupSlot: Decodable {
        let ready: String
        let observed, count: Int
    }
    var startup_slots: [String: StartupSlot]? = nil
    var wait_policy: Preferences? = nil
    var family: Preferences? = nil
    var coordination: Preferences? = nil
    var startupSummary: String {
        let owners = coordination.map { " · " + $0.summary } ?? ""
        return slotSummary + owners + (wait_policy.map { " · " + $0.summary } ?? "")
    }
    private var slotSummary: String {
        guard let slots = startup_slots else { return "Readiness unavailable" }
        if slots.isEmpty { return "No required startup slots" }
        return slots.sorted { $0.key < $1.key }.map { name, slot in
            "\(name) · \(slot.observed)/\(slot.count) \(slot.ready)"
        }.joined(separator: " · ") + (family.map { " · " + $0.summary } ?? "")
    }
    struct Preferences: Decodable, Hashable { let summary: String }
    var terminal_preferences: Preferences? = nil
    var connected_builds: ConnectedBuilds? = nil
    let alias, status: String
    let lineage, worktree, role: String?
    let archived: Bool?
    let epoch: Int?
    let reason: String?
    let bound, fork, configured: Bool
    var id: SeatIdentity {
        SeatIdentity(alias: alias, lineage: lineage, worktree: worktree, configured: configured)
    }
}

struct LaunchName: Decodable {
    let name, alias, worktree_key, checkout: String
}

struct Team: Decodable, Identifiable {
    let deployment, repository, coverage: String
    let name, worktree: String?
    let counts: [String: Int?]?
    let configurations: [Configuration]?
    let seats: [Seat]
    var launch_names: [LaunchName]? = nil
    var id: String { deployment }
    var title: String { name ?? repository }

    func needsIdentifier(in teams: [Team]) -> Bool {
        teams.contains { $0.id != id && $0.repository == repository && $0.title == title }
    }

    func menuTitle(in teams: [Team]) -> String {
        let label = name == nil || name == repository ? repository : "\(repository) · \(title)"
        if needsIdentifier(in: teams) {
            return "\(label) · \(id)"
        }
        return label
    }
}

struct UsageResponse: Decodable {
    let deployment, refreshed_at: String
    let usage: Usage
}

struct TokenCounts: Decodable {
    let totalTokens, inputTokens, cachedInputTokens, cacheWriteInputTokens: Int64
    let outputTokens, reasoningOutputTokens: Int64
}

struct Totals: Decodable { let root, child: TokenCounts }
struct Coverage: Decodable { let threads, baseline_intervals, counter_gaps: Int }

struct Day: Decodable {
    let connected_seconds, active_seconds: Double
    let tokens_per_hour: Double?
    let token_samples, clock_gaps, inclusive_tokens: Int64
}

struct Timing: Decodable {
    let days: [String: Day]
    let denominator: String
    let summary: Day
    enum CodingKeys: String, CodingKey { case days, denominator }
    init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        days = try fields.decode([String: Day].self, forKey: .days)
        denominator = try fields.decode(String.self, forKey: .denominator)
        summary = try Day(from: decoder)
    }
}

struct Usage: Decodable {
    let schema, retention_days: Int
    let enabled: Bool
    let coverage_mode: String
    let seat: String?
    let coverage: Coverage
    let totals: Totals
    let timing: Timing
    let seats: [String: Totals]
}
