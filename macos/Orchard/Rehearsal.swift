import Combine
import Foundation

enum Arrangement: String, CaseIterable {
    case outline = "Outline"
    case wheel = "Wheel"
}
struct Placement {
    let sidebar: Bool
    let compact: Bool
    let wheelSlots: Int
    init(width: CGFloat, mode: Arrangement) {
        sidebar = mode == .outline && width >= 870
        compact = width - (sidebar ? 204 : 0) < 635
        wheelSlots = width < 720 ? 3 : width < 1100 ? 5 : 7
    }
}

// The runtime accepts no files, commands, saved identities or real terminals.
// The tests compare this generated world with a separately decoded reader inventory.
struct Grove: Equatable {
    struct Group: Identifiable, Equatable {
        let id: String
        let label: String
        let shortcut: String
        let decision: String?
        let members: [Leaf]
        var root: Leaf { members[0] }
        var title: String { shortcut == "birch-west" ? "Birch West" : label }
    }
    struct Leaf: Identifiable, Hashable {
        let id, team, alias, role, lineage: String
        let generation: Int
        let parent, terminal: String?
        let status: Status
        var caption: String { "\(alias) · G\(generation)" }
    }
    enum Status: String { case running, parked, waiting, archived }
    let groups: [Group]
    let routes: [String: String]
    static let sizes = [1, 5, 30]

    static func startupSize(_ arguments: [String]) -> Int {
        guard let flag = arguments.firstIndex(of: "--roster"),
            arguments.indices.contains(flag + 1),
            let count = Int(arguments[flag + 1]), sizes.contains(count)
        else { return 5 }
        return count
    }

    init(size: Int) {
        precondition(Self.sizes.contains(size))
        let labels =
            "Apricot Birch Cedar Damson Elder Fig Gala Hazel Iris Juniper Kiwi Lime Maple Nectar Olive Peach Quince Rowan Spruce Tamarind Ume Vine Willow Yuzu Zinnia Apple Bay Clover Drift Birch"
            .components(separatedBy: " ")
        let blocked = size == 1 ? 0 : size == 5 ? 3 : 24
        groups = (0..<size).map { index in
            let name = labels[index]
            let key = "T\(size)-\(String(format:"%02d",index+1))"
            let engine = "\(key)-E2"
            func seat(_ alias: String, _ role: String, _ generation: Int, _ state: Status) -> Leaf {
                let letter = String(alias.prefix(1)).uppercased() + (alias == "reader" ? "D" : "")
                return Leaf(
                    id: "\(key)-\(letter)\(generation)", team: key, alias: alias, role: role,
                    lineage: "\(key)-\(letter)", generation: generation,
                    parent: alias == "reader" ? engine : nil,
                    terminal: state == .running ? "PTY-\(engine)" : nil, status: state)
            }
            return Group(
                id: key, label: name, shortcut: index == 29 ? "birch-west" : name.lowercased(),
                decision: index == blocked ? "Decision on sample schedule" : nil,
                members: [
                    seat("engine", "Builder", 2, .running), seat("review", "Review", 1, .parked),
                    seat("reader", "Reader", 1, .waiting), seat("engine", "Builder", 1, .archived),
                ])
        }
        let ids = groups.map(\.id)
        routes = size == 1 ? [:] : Dictionary(uniqueKeysWithValues: zip(ids, ids.dropFirst() + [ids[0]]))
    }

    func team(_ id: String) -> Group? { groups.first { $0.id == id } }
    func matching(_ text: String) -> [Group] {
        let query = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return groups.filter {
            query.isEmpty || "\($0.title) \($0.shortcut) \($0.id)".localizedCaseInsensitiveContains(query)
        }
    }
}

enum Scenario: String, CaseIterable {
    case normal = "Connected"
    case offline = "Offline"
    case denied = "Access denied"
    case competing = "Competing client"
    case stale = "Newer generation"
    case removed = "Selection removed"
    case empty = "Empty roster"
    case lost = "Lost resume reply"

    var explanation: String {
        switch self {
        case .normal: return ""
        case .offline: return "Offline. Showing the last snapshot. Reconnect before continuing."
        case .denied: return "Access denied. Verify the original permission before continuing."
        case .competing: return "Another client has control. Wait for the original owner."
        case .stale: return "Generation changed. Keep this selection on hold until verified."
        case .removed: return "Reconnect to restore the missing team and its history."
        case .empty: return "No teams available. Reconnect to restore your selection and history."
        case .lost: return "The next resume will lose its reply. Check its receipt before continuing."
        }
    }
}

final class Rehearsal: ObservableObject {
    typealias Leaf = Grove.Leaf
    struct Review: Identifiable, Equatable {
        let id: UUID
        let target: Leaf
        let revision: Int
    }
    let grove: Grove
    @Published private(set) var selected: Leaf
    @Published private(set) var pins: Set<String>
    @Published private(set) var recent: [Leaf]
    @Published private(set) var scenario = Scenario.normal
    @Published private(set) var revision = 1
    @Published private(set) var back: [Leaf] = []
    @Published private(set) var forward: [Leaf] = []
    @Published private(set) var review: Review?
    @Published private(set) var pending: Review?
    @Published private(set) var receipts: [Review] = []
    @Published private(set) var focus: Leaf?
    // This independent in-memory log represents the demo terminal's side of the exchange.
    // Losing a reply never removes the one original entry or synthesizes a receipt from the sheet.
    private var completed: [UUID: Review] = [:]
    var attempts: Int { completed.count }
    @Published private(set) var message = ""
    @Published private(set) var missing: Leaf?
    @Published var collapsed: Set<String> = []

    init(size: Int) {
        let snapshot = Grove(size: size)
        grove = snapshot
        selected = snapshot.groups[0].root
        pins = [snapshot.groups[0].id]
        recent = snapshot.groups.map(\.root)
    }
    var current: Grove.Group { grove.team(selected.team)! }
    var attention: Grove.Group? { visible.first { $0.decision != nil } }
    var visible: [Grove.Group] {
        guard scenario != .empty else { return [] }
        guard let missing else { return grove.groups }
        return grove.groups.filter { $0.id != missing.team }
    }
    var sorted: [Grove.Group] {
        visible.filter { pins.contains($0.id) } + visible.filter { !pins.contains($0.id) }
    }
    var unavailable: Bool { !visible.contains(current) }
    var recoveryText: String {
        guard let missing, let held = grove.team(missing.team) else { return scenario.explanation }
        let original = "Missing \(held.shortcut) · \(missing.id) is on hold."
        let inspection = unavailable ? "" : " Inspecting \(current.shortcut) · \(selected.id) only."
        return "\(original)\(inspection) \(scenario.explanation)"
    }
    var allowsAction: Bool {
        !unavailable && pending == nil && review == nil && (scenario == .normal || scenario == .lost)
    }
    func terminal(_ leaf: Leaf) -> String? {
        if let receipt = receipts.first(where: { $0.target == leaf }) {
            return "PTY-\(receipt.target.id)"
        }
        return leaf.terminal
    }
    func state(_ leaf: Leaf) -> String {
        if pending?.target == leaf { return "Unknown" }
        return terminal(leaf) != nil ? "Running" : leaf.status.rawValue.capitalized
    }
    func canResume(_ leaf: Leaf) -> Bool {
        allowsAction && selected == leaf && leaf.status == .parked && terminal(leaf) == nil
    }
    func pin(_ id: String) {
        guard visible.contains(where: { $0.id == id }) else { return }
        if !pins.insert(id).inserted { pins.remove(id) }
    }

    private func valid(_ leaf: Leaf) -> Bool {
        visible.contains { $0.id == leaf.team && $0.members.contains(leaf) }
    }
    private func land(_ leaf: Leaf) {
        selected = leaf
        if leaf.parent != nil { collapsed.remove(leaf.team) }
        message = ""
        focus = nil
    }
    func select(_ leaf: Leaf) {
        guard review == nil, valid(leaf) else { return }
        if selected == leaf {
            if leaf.parent != nil { collapsed.remove(leaf.team) }
            return
        }
        back.append(selected)
        // Inspection must not evict a missing destination on either side of the cursor.
        if back.count > 100, let index = back.dropLast().firstIndex(where: valid) {
            back.remove(at: index)
        }
        if let missing, forward.contains(where: { $0.team == missing.team }) {
            if forward.last == leaf { forward.removeLast() }
        } else {
            forward.removeAll()
        }
        land(leaf)
    }
    // Only the immediate destination may be traversed. Recheck even after a menu was opened.
    private func destination(previous: Bool) -> Leaf? {
        guard review == nil, let target = previous ? back.last : forward.last, valid(target) else {
            return nil
        }
        return target
    }
    var canGoBack: Bool { destination(previous: true) != nil }
    var canGoForward: Bool { destination(previous: false) != nil }

    func history(previous: Bool) {
        guard let target = destination(previous: previous) else { return }
        if previous {
            forward.append(selected)
            back.removeLast()
        } else {
            back.append(selected)
            forward.removeLast()
        }
        land(target)
    }
    func neighbor(_ delta: Int) -> Grove.Group? {
        let teams = visible
        guard let index = teams.firstIndex(of: current), teams.count > 1 else { return nil }
        let n = teams.count
        return teams[(index + delta % n + n) % n]
    }
    func step(_ delta: Int) {
        if let group = neighbor(delta) { select(group.root) }
    }
    func wheel(slots: Int) -> [Grove.Group] {
        guard !unavailable else { return [] }
        if visible.count == 1 { return [current] }
        let count = min(slots, visible.count)
        return (0..<count).compactMap { neighbor($0 - count / 2) }
    }
    func pickTerminal(_ delta: Int) {
        let entries = recent.filter(valid)
        guard !entries.isEmpty else { return }
        let index = entries.firstIndex(of: selected) ?? entries.firstIndex(of: current.root) ?? 0
        let n = entries.count
        select(entries[(index + delta % n + n) % n])
    }
    func toggleChild() {
        let id = current.id
        if !collapsed.insert(id).inserted { collapsed.remove(id) }
    }
    func refresh(_ next: Scenario) {
        revision += 1
        if next == .removed {
            if missing == nil { missing = selected }
        } else if next != .empty {
            missing = nil
        }
        scenario = next
        message = review == nil ? "Snapshot \(revision) checked" : "Snapshot changed. Review again."
        review = nil
        focus = nil
    }
    func inspectResume(_ leaf: Leaf) {
        guard canResume(leaf) else { return }
        review = Review(id: UUID(), target: leaf, revision: revision)
    }
    func cancel() { review = nil }
    func confirm(_ request: Review) {
        guard request == review else { return }
        review = nil
        guard request.revision == revision, valid(request.target), canResume(request.target) else { return }
        guard completed[request.id] == nil else { return }
        completed[request.id] = request
        if scenario == .lost {
            pending = request
            message = ""
        } else {
            finish(request)
        }
    }
    func reconcile(_ original: Review) {
        guard original == pending, scenario == .normal, valid(original.target),
            let receipt = completed[original.id], receipt == original
        else { return }
        pending = nil
        finish(receipt)
    }
    private func finish(_ receipt: Review) {
        receipts.append(receipt)
        recent.insert(receipt.target, at: 0)
        message = "Resumed \(receipt.target.id) once · receipt \(receipt.id.uuidString.prefix(8))"
    }
    func showTerminal(_ leaf: Leaf) {
        guard allowsAction, selected == leaf, valid(leaf), terminal(leaf) != nil else { return }
        focus = leaf
        recent.removeAll { $0 == leaf }
        recent.insert(leaf, at: 0)
        message = "Focused \(terminal(leaf)!) · existing terminal"
    }
    func dismissTerminal() {
        focus = nil
        message = ""
    }
}
