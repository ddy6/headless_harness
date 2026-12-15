import Foundation

// Optional, local-only paired input. No path or imported identity is bundled into either UI.
private struct Overlay: Decodable {
    struct Row: Decodable {
        struct Member: Decodable {
            let id, alias, role, state, lineage: String
            let generation: Int
            let parent, terminal: String?
        }
        let id, label, shortcut: String
        let members: [Member]
        let requires: String?
    }
    struct Route: Decodable { let sender, recipient, kind: String }
    enum CodingKeys: String, CodingKey {
        case fixtureOnly = "fixture_only"
        case liveAuthority = "live_authority"
        case start, groups, routes
    }
    let fixtureOnly, liveAuthority: Bool
    let start: String
    let groups: [Row]
    let routes: [Route]
}

private func compare(_ directory: URL, _ grove: Grove) throws {
    let json = JSONDecoder()
    let data = try Data(contentsOf: directory.appendingPathComponent("teams.json"))
    let header = try json.decode(Header.self, from: data)
    precondition(header.ok && header.command == "teams" && header.schema == 1)
    let rows = try json.decode(TeamsResponse.self, from: data).teams.teams
    let overlay = try Data(contentsOf: directory.appendingPathComponent("tasks.json"))
    let sample = try json.decode(Overlay.self, from: overlay)
    precondition(sample.fixtureOnly && !sample.liveAuthority && rows.count == grove.groups.count)
    precondition(sample.groups.count == rows.count && sample.start == rows[0].id)
    var keys = [String: String]()
    func pair(_ old: String, _ new: String) {
        if let previous = keys[old] {
            precondition(new == previous)
        } else {
            precondition(!keys.values.contains(new))
            keys[old] = new
        }
    }
    for (index, row) in rows.enumerated() {
        let demo = grove.groups[index]
        let original = sample.groups[index]
        precondition(row.coverage == "available" && row.repository == demo.label)
        precondition(
            row.seats.map(\.alias) == ["engine", "review"]
                && row.seats.allSatisfy { !$0.bound && $0.status == "unlaunched" })
        precondition(row.launch_names?.first?.name == demo.shortcut && row.id == original.id)
        precondition(
            original.label == demo.label && original.shortcut == demo.shortcut
                && original.requires == demo.decision)
        pair(original.id, demo.id)
        precondition(original.members.count == demo.members.count)
        for (member, leaf) in zip(original.members, demo.members) {
            pair(member.id, leaf.id)
            pair(member.lineage, leaf.lineage)
            if let t = member.terminal { pair(t, leaf.terminal!) }
            precondition((member.terminal == nil) == (leaf.terminal == nil))
            precondition(
                member.alias == leaf.alias && member.role == leaf.role && member.generation == leaf.generation
            )
            precondition(
                member.state == leaf.status.rawValue && member.parent.map { keys[$0]! } == leaf.parent)
        }
    }
    precondition(sample.routes.count == grove.routes.count)
    precondition(Set(sample.routes.map(\.sender)).count == sample.routes.count)
    for route in sample.routes {
        precondition(
            route.kind == "review request" && grove.routes[keys[route.sender]!] == keys[route.recipient]!)
    }
    let object = try JSONSerialization.jsonObject(with: overlay) as! [String: Any]
    let tasks = object["tasks"] as! [[String: Any]]
    precondition(tasks.count == 4)
    for (index, t) in tasks.enumerated() {
        let expected = (t["goal"] as! [Any]).map { value in
            let entry = String(describing: value)
            return keys[entry] ?? entry
        }
        precondition(t["id"] as? String == "T\(index+1)" && expected == goal(index + 1, grove))
    }
    print("Paired reader and task fixture", rows.count, keys.count, "remapped IDs")
}

private func goal(_ number: Int, _ g: Grove) -> [String] {
    let groups = g.groups
    let n = groups.count
    switch number {
    case 1:
        let blocked = groups.first { $0.decision != nil }!
        return [blocked.id, blocked.decision!]
    case 2:
        let team = groups[2 % n]
        return [team.id, team.members[2].id, team.root.id, "waiting"]
    case 3:
        let team = groups.last!
        return [team.id, team.root.lineage, "2", team.root.terminal!]
    default:
        let team = groups[1 % n]
        return [team.id, team.members[1].lineage, "1", "one simulated resume"]
    }
}

// Exercises the same selection, transition and receipt handlers as the views.
// Width and mode choose routes. There are no screenshots, input events or user timings here.
private func trial(_ size: Int, _ mode: Arrangement, _ width: Int, _ number: Int) {
    let model = Rehearsal(size: size)
    let layout = Placement(width: CGFloat(width), mode: mode)
    let groups = model.grove.groups
    func navigate(_ destination: Grove.Group) {
        if mode == .wheel {
            if model.wheel(slots: layout.wheelSlots).contains(destination) {
                model.step(groups.firstIndex(of: destination)! - groups.firstIndex(of: model.current)!)
            } else {
                model.select(
                    model.grove.matching(destination.shortcut).first { $0.shortcut == destination.shortcut }!
                        .root)
            }
        } else {
            let entries = layout.sidebar ? model.sorted : model.visible
            model.select(entries.first { $0.id == destination.id }!.root)
        }
        precondition(model.current == destination)
    }
    let actual: [String]
    switch number {
    case 1:
        model.select(model.attention!.root)
        actual = [model.selected.team, model.current.decision!]
    case 2:
        navigate(groups[2 % size])
        model.select(model.current.members.first { $0.parent != nil }!)
        actual = [
            model.current.id, model.selected.id, model.selected.parent!, model.selected.status.rawValue,
        ]
    case 3:
        navigate(groups.last!)
        precondition(model.focus == nil)
        model.showTerminal(model.selected)
        let leaf = model.focus!
        actual = [model.current.id, leaf.lineage, String(leaf.generation), model.terminal(leaf)!]
        precondition(model.recent.count == size && model.attempts == 0)
    default:
        navigate(groups[1 % size])
        model.select(model.current.members[1])
        model.inspectResume(model.selected)
        let review = model.review!
        precondition(model.attempts == 0)
        model.confirm(review)
        model.confirm(review)
        precondition(
            model.receipts == [review] && model.attempts == 1 && model.state(model.selected) == "Running")
        actual = [
            model.current.id, review.target.lineage, String(review.target.generation), "one simulated resume",
        ]
    }
    precondition(actual == goal(number, model.grove))
    print("PASS model", mode.rawValue, size, width, number, actual.joined(separator: "/"))
}

private func recovery(_ size: Int) {
    let model = Rehearsal(size: size)
    let team = model.grove.groups.last!
    let engine = team.root
    let review = team.members[1]
    let reader = team.members[2]
    let old = team.members[3]
    model.select(engine)
    if size > 1 {
        model.pin(team.id)
        precondition(model.pins.contains(team.id))
        model.step(1)
        precondition(model.current == model.grove.groups[0])
        model.history(previous: true)
        precondition(model.selected == engine)
        model.history(previous: false)
        model.step(-1)
        precondition(model.selected == engine)
        model.pickTerminal(1)
        model.pickTerminal(-1)
        precondition(model.selected == engine)
    }
    model.toggleChild()
    model.select(reader)
    precondition(model.collapsed.isEmpty && model.selected == reader)
    model.select(old)
    model.showTerminal(engine)
    model.showTerminal(old)
    precondition(model.focus == nil && model.selected == old && old.lineage == engine.lineage)
    model.select(review)
    model.inspectResume(review)
    let cancelled = model.review!
    model.cancel()
    model.confirm(cancelled)
    precondition(model.attempts == 0)
    for fault in [Scenario.empty, .removed, .offline, .competing, .stale, .denied] {
        model.inspectResume(review)
        let request = model.review!
        model.refresh(fault)
        model.confirm(request)
        model.inspectResume(review)
        precondition(model.selected == review && model.review == nil && !model.allowsAction)
        if fault == .removed || fault == .empty { precondition(model.unavailable) }
        model.select(engine)
        model.showTerminal(engine)
        precondition(model.focus == nil && model.attempts == 0)
        if fault == .removed && size > 1 {
            model.select(model.visible[0].root)
            let window = model.wheel(slots: 7)
            precondition(Set(window.map(\.id)).count == window.count)
            model.refresh(fault)
            precondition(!model.visible.contains(team))
        }
        model.refresh(.normal)
        model.select(review)
        model.confirm(request)
        precondition(model.attempts == 0)
    }
    model.refresh(.lost)
    model.inspectResume(review)
    let spent = model.review!
    model.confirm(spent)
    precondition(model.receipts.isEmpty && model.pending == spent && model.attempts == 1)
    model.reconcile(spent)
    model.refresh(.offline)
    model.refresh(.normal)
    model.reconcile(.init(id: spent.id, target: engine, revision: spent.revision))
    model.reconcile(cancelled)
    model.confirm(spent)
    model.inspectResume(review)
    precondition(model.review == nil && model.pending == spent && model.attempts == 1)
    model.reconcile(spent)
    model.reconcile(spent)
    model.inspectResume(review)
    precondition(
        model.receipts == [spent] && model.attempts == 1 && model.pending == nil && model.review == nil)
    model.showTerminal(review)
    precondition(model.focus == review && model.recent.first == review)
    model.refresh(.normal)
    precondition(model.selected == review && model.receipts == [spent])
    if size == 30 {
        let matches = model.grove.matching("Birch")
        precondition(matches.count == 2 && matches[0].id != matches[1].id)
        precondition(model.grove.matching("birch-west") == [team])
    }
    print("PASS recovery", size)
}

// Model both entry points, including the history cursor on either side of an unavailable team.
private func historyRecovery(_ size: Int, _ mode: Arrangement) {
    let model = Rehearsal(size: size)
    let first = model.current
    let birch = model.grove.groups[1 % size]
    func chooseBirch() {
        if mode == .wheel && size > 1 {
            model.step(1)
        } else {
            model.select(birch.root)
        }
        precondition(model.selected == birch.root)
    }
    func blocked(_ previous: Bool) {
        let here = model.selected
        let back = model.back
        let forward = model.forward
        precondition(!(previous ? model.canGoBack : model.canGoForward))
        model.history(previous: previous)
        precondition(model.selected == here && model.back == back && model.forward == forward)
    }

    // Both nonempty stacks are on hold when all teams disappear.
    model.select(first.members[2])
    model.select(first.members[1])
    model.history(previous: true)
    precondition(model.canGoBack && model.canGoForward)
    model.refresh(.empty)
    blocked(true)
    blocked(false)
    model.select(birch.root)
    model.showTerminal(first.root)
    precondition(model.selected == first.members[2] && model.focus == nil)
    model.refresh(.normal)
    precondition(model.canGoBack && model.canGoForward)
    model.history(previous: false)
    precondition(model.selected == first.members[1])
    model.inspectResume(model.selected)
    let stale = model.review!
    blocked(true)
    model.refresh(.removed)
    model.confirm(stale)
    blocked(true)
    precondition(model.review == nil && model.attempts == 0)
    model.refresh(.normal)
    model.select(first.root)
    if size == 1 { return }

    chooseBirch()
    model.refresh(.removed)
    precondition(model.unavailable && model.missing == birch.root)
    precondition(model.recoveryText.contains(birch.root.id) && !model.recoveryText.contains("Inspecting"))
    let banner = model.attention!
    model.select(banner.root)
    model.refresh(.removed)
    precondition(model.selected == banner.root && !model.unavailable && model.missing == birch.root)
    precondition(
        model.recoveryText.contains(birch.root.id)
            && model.recoveryText.contains("Inspecting \(banner.shortcut)"))
    precondition(model.recoveryText.contains(banner.root.id) && model.recoveryText.contains("Reconnect"))
    blocked(true)
    model.showTerminal(banner.root)
    precondition(!model.allowsAction && model.focus == nil && model.attempts == 0)
    model.refresh(.normal)
    precondition(model.selected == banner.root && model.canGoBack && model.missing == nil)
    model.history(previous: true)
    precondition(model.selected == birch.root)

    // Going back from a missing selection puts that missing leaf at the front of Forward.
    model.refresh(.removed)
    precondition(model.canGoBack)
    model.history(previous: true)
    precondition(model.selected == first.root && model.forward.last == birch.root)
    blocked(false)
    model.select(banner.members[1])
    model.inspectResume(model.selected)
    precondition(model.review == nil && model.attempts == 0)
    blocked(false)
    model.refresh(.empty)
    blocked(true)
    blocked(false)
    model.refresh(.normal)
    precondition(model.canGoForward)
    model.history(previous: false)
    precondition(model.selected == birch.root)

    // The uncertain request remains with the original seat through removal and inspection.
    model.select(birch.members[1])
    model.refresh(.lost)
    model.inspectResume(model.selected)
    let original = model.review!
    model.confirm(original)
    model.refresh(.removed)
    model.select(banner.root)
    blocked(true)
    model.reconcile(original)
    precondition(model.missing == original.target && model.pending == original && model.receipts.isEmpty)
    model.refresh(.normal)
    model.showTerminal(banner.root)
    model.reconcile(.init(id: original.id, target: banner.members[1], revision: original.revision))
    precondition(model.pending == original && model.focus == nil)
    model.history(previous: true)
    precondition(model.selected == original.target && model.pending == original)
    model.reconcile(original)
    model.confirm(original)
    precondition(model.receipts == [original] && model.attempts == 1 && model.pending == nil)
    precondition(model.terminal(banner.members[1]) == nil)
}

@main enum Checks {
    static func main() throws {
        for args in [[], ["--roster"], ["--roster", "42"], ["--roster", "invalid"]] {
            precondition(Grove.startupSize(args) == 5)
        }
        for size in Grove.sizes {
            precondition(Grove.startupSize(["app", "--roster", String(size)]) == size)
            if CommandLine.arguments.count > 1 {
                try compare(
                    URL(fileURLWithPath: CommandLine.arguments[1]).appendingPathComponent(String(size)),
                    Grove(size: size))
            }
            for mode in Arrangement.allCases {
                historyRecovery(size, mode)
                print("PASS history", mode.rawValue, size)
                for width in [550, 980, 1280] {
                    for task in 1...4 { trial(size, mode, width, task) }
                }
            }
            recovery(size)
        }
    }
}
