import AppKit
import ApplicationServices
import Darwin
import Foundation

// A read-only probe of the actual Reader window after an operator opens a fixture view.
@main
private struct AccessibilityChecks {
    static func main() {
        do { try run(Array(CommandLine.arguments.dropFirst())) }
        catch let error as DesktopUnavailable {
            FileHandle.standardError.write(Data("Desktop unavailable: \(error.message)\n".utf8))
            exit(77)
        } catch {
            FileHandle.standardError.write(Data("Accessibility check failed: \(error)\n".utf8))
            exit(1)
        }
    }

    static func run(_ args: [String]) throws {
        if args == ["--self-test"] {
            try checkWindowSelection()
            try checkGroupingDetection()
            return
        }
        guard args.count == 3, ["team", "usage"].contains(args[1]), isatty(STDIN_FILENO) == 0 else {
            throw CheckFailure("Usage: AccessibilityChecks APP team|usage DEPLOYMENT < matching-cli-report.json")
        }
        let data = FileHandle.standardInput.readDataToEndOfFile()
        let expected = try Expectations(report: data, mode: args[1], deployment: args[2])
        guard CGSessionCopyCurrentDictionary() != nil else {
            throw DesktopUnavailable(message: "Run in the graphical macOS login session.")
        }
        guard AXIsProcessTrusted() else {
            throw DesktopUnavailable(message: "Run from a terminal already authorized to read Accessibility.")
        }
        let bundleURL = URL(fileURLWithPath: args[0], isDirectory: true).resolvingSymlinksInPath()
        let identifier = "org.headless-harness.teams"
        guard Bundle(url: bundleURL)?.bundleIdentifier == identifier else {
            throw CheckFailure("APP must be the exact Harness Teams.app bundle under test.")
        }
        let applications = NSRunningApplication.runningApplications(withBundleIdentifier: identifier)
            .filter { $0.bundleURL?.resolvingSymlinksInPath() == bundleURL && !$0.isTerminated }
        guard applications.count == 1, let app = applications.first else {
            throw CheckFailure("Open exactly one instance of that bundle in Finder and select the fixture view.")
        }
        let root = AXUIElementCreateApplication(app.processIdentifier)
        _ = AXUIElementSetMessagingTimeout(root, 0.5)

        let deadline = ContinuousClock.now + .seconds(5)
        let windowRequirement = "A standard, nonminimized Harness Teams main or focused window"
        var missing = [windowRequirement]
        repeat {
            if let window = readerWindow(of: root, pid: app.processIdentifier) {
                let snapshot = try inspect(window, expected: expected, deadline: ContinuousClock.now + .seconds(2))
                missing = expected.missing(from: snapshot)
                if missing.isEmpty {
                    print("PASS \(args[1]) · \(expected.rows.count) labeled rows · \(expected.controls.count) disclosures · UTC refresh")
                    return
                }
            } else { missing = [windowRequirement] }
            Thread.sleep(forTimeInterval: 0.1)
        } while ContinuousClock.now < deadline
        throw CheckFailure("Missing from the selected window:\n  " + missing.joined(separator: "\n  "))
    }

    static func checkWindowSelection() throws {
        let appPID: pid_t = 123
        let reader = WindowIdentity(pid: appPID, role: kAXWindowRole, subrole: kAXStandardWindowSubrole,
                                    minimized: false, title: "Harness Teams – harness 0.0.6.dev2")
        var dialog = reader
        dialog.subrole = kAXDialogSubrole
        for windows in [[dialog, reader], [reader, dialog]] {
            let readerIndex = windows.firstIndex { $0.subrole == kAXStandardWindowSubrole }!
            let dialogIndex = 1 - readerIndex
            func select(main: Int?, focused: Int?) -> Int? {
                selectReaderWindow(lookup: { key in
                    switch key {
                    case kAXMainWindowAttribute: return main
                    case kAXFocusedWindowAttribute: return focused
                    default: return nil
                    }
                }, matching: { windows[$0].isReader(for: appPID) })
            }
            guard select(main: readerIndex, focused: dialogIndex) == readerIndex,
                  select(main: dialogIndex, focused: readerIndex) == readerIndex,
                  select(main: nil, focused: readerIndex) == readerIndex,
                  select(main: dialogIndex, focused: dialogIndex) == nil,
                  select(main: nil, focused: nil) == nil else {
                throw CheckFailure("The window selector failed with an auxiliary dialog.")
            }
        }
        var minimized = reader
        minimized.minimized = true
        var unrelated = reader
        unrelated.title = "Settings"
        guard !reader.isReader(for: appPID + 1), !minimized.isReader(for: appPID),
              !unrelated.isReader(for: appPID) else {
            throw CheckFailure("The window selector accepted a foreign, minimized or unrelated window.")
        }
        print("PASS main and focused reader window selection with an auxiliary dialog")
    }

    static func checkGroupingDetection() throws {
        let expected = Expectations(rows: ["Configured: 2", "Roots: 2", "engine: unlaunched",
                                           "Connected seconds: 40", "Active seconds: 20",
                                           "Tokens per managed root-hour: Unavailable", "Clock gaps: 0",
                                           "Clock gaps: 0"], deployment: "disposable")
        let refresh = "Refreshed: 2026-12-08T12:00:00+00:00"
        var grouped = SeenLabels()
        grouped.addStatic([refresh, "disposable", "Configured, Value: 2 2 0 0 0 0",
                           "Observed time 40 20 2,700 2 0", "unlaunched"])
        guard expected.missing(from: grouped).count == 7 else {
            throw CheckFailure("The predicate accepted grouped or nameless values.")
        }
        var separate = SeenLabels()
        for row in expected.rows + [refresh, "disposable"] { separate.addStatic([row]) }
        guard expected.missing(from: separate).isEmpty else {
            throw CheckFailure("The predicate rejected separate static labels.")
        }
        separate.staticLabels["Clock gaps: 0"] = 1
        guard expected.missing(from: separate).count == 1 else {
            throw CheckFailure("The predicate accepted a missing duplicate label.")
        }
        let header = Expectations(rows: [], controls: ["Team details"], deployment: "disposable",
                                  worktrees: ["/Orchard"])
        separate.addStatic(["Configuration path: /Orchard"])
        separate.allLabels.formUnion(["Team details", "Configuration worktree", "/Orchard"])
        guard header.missing(from: separate).count == 2 else {
            throw CheckFailure("Summary text satisfied an interactive Team control.")
        }
        separate.controls.insert("Team details")
        for value in ["/Orchard", "Orchard"] {
            separate.worktreePicker = WorktreeSelection(value: value, help: "/Orchard")
            guard header.missing(from: separate).isEmpty else {
                throw CheckFailure("The picker and expanded configuration should agree for \(value).")
            }
        }
        for help in [nil, "/Harbor", "/other/Orchard"] as [String?] {
            separate.worktreePicker = WorktreeSelection(value: "Orchard", help: help)
            guard !header.missing(from: separate).isEmpty else {
                throw CheckFailure("The picker leaf was accepted without matching path evidence.")
            }
        }
        let sameLeaf = WorktreeSelection(value: "Orchard", help: "/a/Orchard")
        guard sameLeaf.path(in: ["/a/Orchard", "/b/Orchard"]) == nil else {
            throw CheckFailure("The picker accepted an ambiguous menu title.")
        }
        separate.worktreePicker = WorktreeSelection(value: "/Orchard", help: nil)
        separate.staticLabels.removeValue(forKey: "Configuration path: /Orchard")
        separate.addStatic(["Configuration path: /Harbor"])
        guard !header.missing(from: separate).isEmpty else {
            throw CheckFailure("The expanded path did not match the picker.")
        }
        print("PASS separate labels, counts, Team disclosure and selected worktree control predicates")
    }
}

private struct CheckFailure: Error, CustomStringConvertible {
    let description: String
    init(_ message: String) { description = message }
}

private struct DesktopUnavailable: Error { let message: String }

private struct WorktreeSelection {
    let value: String
    let help: String?

    func path(in worktrees: Set<String>) -> String? {
        if worktrees.contains(value) {
            return help == nil || help == value ? value : nil
        }
        guard let help, worktrees.contains(help) else { return nil }
        // The native menu uses a leaf title only when that title is unique.
        let matches = worktrees.filter { URL(fileURLWithPath: $0).lastPathComponent == value }
        return matches == [help] ? help : nil
    }
}

private struct SeenLabels {
    var staticLabels: [String: Int] = [:]
    var allLabels: Set<String> = []
    var controls: Set<String> = []
    var worktreePicker: WorktreeSelection?
    var seatRowValues: Set<String> = []

    mutating func addStatic(_ labels: Set<String>) {
        for label in labels { staticLabels[label, default: 0] += 1 }
    }
}

private struct Expectations {
    let rows: [String]
    let controls: Set<String>
    let deployment: String
    let worktrees: Set<String>
    let seatLabels: Set<String>

    init(rows: [String], controls: Set<String> = [], deployment: String,
         worktrees: Set<String> = [], seatLabels: Set<String> = []) {
        self.rows = rows
        self.controls = controls
        self.deployment = deployment
        self.worktrees = worktrees
        self.seatLabels = seatLabels
    }

    init(report: Data, mode: String, deployment: String) throws {
        let decoder = JSONDecoder()
        let envelope = try decoder.decode(Header.self, from: report)
        let command = mode == "team" ? "teams" : "teams usage"
        guard envelope.schema == 1, envelope.ok, envelope.category == "ok", envelope.command == command else {
            throw CheckFailure("Provide the successful schema-1 \(command) JSON for this fixture.")
        }
        if mode == "team" {
            let inventory = try decoder.decode(TeamsResponse.self, from: report).teams
            guard let team = inventory.teams.first(where: { $0.id == deployment }),
                  let counts = team.counts, !team.seats.isEmpty else {
                throw CheckFailure("Choose a fixture team with recorded counts and visible seats.")
            }
            let keys = ["configured", "roots", "bound", "forks", "retired", "archived"]
            let rows = ["Coverage: \(team.coverage)"] + keys.map { key in
                "\(key.capitalized): \((counts[key] ?? nil).map(String.init) ?? "Unavailable")"
            } + ["Deployment ID: \(deployment)"]
            self.init(rows: rows, controls: ["Team details"], deployment: deployment,
                      worktrees: Set((team.configurations ?? []).map(\.path)),
                      seatLabels: Set(team.seats.map { normalize("\($0.alias): \($0.status)") }))
        } else {
            let result = try decoder.decode(UsageResponse.self, from: report)
            guard result.deployment == deployment, result.usage.schema == 1 else {
                throw CheckFailure("The report's deployment ID or Usage schema did not match.")
            }
            let usage = result.usage
            var rows = ["Collection: \(usage.enabled ? "Enabled" : "Disabled")",
                        "Retention: \(usage.retention_days) days",
                        "Observed threads: \(usage.coverage.threads)",
                        "Baseline intervals: \(usage.coverage.baseline_intervals)",
                        "Counter gaps: \(usage.coverage.counter_gaps)"]
            var controls = Set<String>()
            if usage.coverage.threads == 0 {
                rows.append("No thread observations in this period.")
            } else {
                for (title, counts) in [("Root tokens", usage.totals.root), ("Child tokens", usage.totals.child)] {
                    controls.insert("\(title) · \(counts.totalTokens.formatted())")
                    rows += ["Input: \(counts.inputTokens.formatted())",
                             "Cached input (subset): \(counts.cachedInputTokens.formatted())",
                             "Cache write input: \(counts.cacheWriteInputTokens.formatted())",
                             "Output: \(counts.outputTokens.formatted())",
                             "Reasoning output (subset): \(counts.reasoningOutputTokens.formatted())"]
                }
            }
            rows += Self.timing(usage.timing.summary)
            for (date, day) in usage.timing.days {
                controls.insert("\(date) UTC")
                rows += Self.timing(day)
            }
            self.init(rows: rows, controls: controls, deployment: deployment)
        }
    }

    static func timing(_ day: Day) -> [String] {
        ["Connected seconds: \(day.connected_seconds.formatted())",
         "Active seconds: \(day.active_seconds.formatted())",
         "Tokens per managed root-hour: \(day.tokens_per_hour?.formatted() ?? "Unavailable")",
         "Token samples: \(day.token_samples.formatted())", "Clock gaps: \(day.clock_gaps.formatted())"]
    }

    func missing(from observed: SeenLabels) -> [String] {
        let expected = Dictionary(grouping: rows.map(normalize), by: { $0 }).mapValues(\.count)
        var missing = expected.keys.sorted().compactMap { label -> String? in
            let found = observed.staticLabels[label, default: 0]
            let needed = expected[label, default: 0]
            return found < needed ? "AXStaticText \(label) (\(found)/\(needed))" : nil
        }
        missing += Set(controls.map(normalize)).subtracting(observed.controls).sorted().map { "Disclosure control \($0)" }
        for seat in seatLabels.sorted() where !observed.seatRowValues.contains(seat) && observed.staticLabels[seat] == nil {
            missing.append("Seat and state \(seat)")
        }
        if !worktrees.isEmpty {
            if let path = observed.worktreePicker?.path(in: worktrees) {
                if observed.staticLabels[normalize("Configuration path: \(path)")] == nil {
                    missing.append("Expanded configuration path matching the picker")
                }
            } else {
                missing.append("Operable Configuration worktree picker with its selected path")
            }
        }
        if !observed.allLabels.contains(deployment) && observed.staticLabels[deployment] == nil
            && observed.staticLabels[normalize("Deployment ID: \(deployment)")] == nil {
            missing.append("Deployment ID \(deployment)")
        }
        if !observed.staticLabels.keys.contains(where: isRefreshLabel) {
            missing.append("AXStaticText Refreshed: <UTC date/time>")
        }
        return missing
    }
}

private func attribute<T>(_ element: AXUIElement, _ name: String) -> T? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else { return nil }
    return value as? T
}

private struct WindowIdentity {
    let pid: pid_t
    let role: String?
    var subrole: String?
    var minimized: Bool?
    var title: String?

    func isReader(for expectedPID: pid_t) -> Bool {
        guard pid == expectedPID, role == kAXWindowRole, subrole == kAXStandardWindowSubrole,
              minimized == false, let title else { return false }
        return title == "Harness Teams" || title.hasPrefix("Harness Teams – ")
    }
}

private func selectReaderWindow<Window>(lookup: (String) -> Window?,
                                        matching isReader: (Window) -> Bool) -> Window? {
    for key in [kAXMainWindowAttribute, kAXFocusedWindowAttribute] {
        if let window = lookup(key), isReader(window) { return window }
    }
    return nil
}

private func readerWindow(of root: AXUIElement, pid: pid_t) -> AXUIElement? {
    selectReaderWindow(lookup: { key -> AXUIElement? in
        var value: CFTypeRef?
        guard AXUIElementCopyAttributeValue(root, key as CFString, &value) == .success,
              let value, CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
        return (value as! AXUIElement)
    }, matching: { window in
        var owner: pid_t = 0
        guard AXUIElementGetPid(window, &owner) == .success else { return false }
        return WindowIdentity(pid: owner, role: attribute(window, kAXRoleAttribute),
                              subrole: attribute(window, kAXSubroleAttribute),
                              minimized: attribute(window, kAXMinimizedAttribute),
                              title: attribute(window, kAXTitleAttribute)).isReader(for: pid)
    })
}

private func inspect(_ root: AXUIElement, expected: Expectations, deadline: ContinuousClock.Instant) throws -> SeenLabels {
    var pending = [root]
    var visited = Set<AXUIElement>()
    var result = SeenLabels()
    let controls = Set(expected.controls.map(normalize))
    while let node = pending.popLast() {
        guard visited.insert(node).inserted else { continue }
        guard ContinuousClock.now < deadline, visited.count <= 1500 else {
            throw CheckFailure("The accessibility tree did not finish within its inspection budget.")
        }
        if (attribute(node, "AXHidden") as Bool?) == true { continue }
        let role: String? = attribute(node, kAXRoleAttribute)
        let labels = Set([kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute]
            .compactMap { attribute(node, $0) as String? }.map(normalize))
        result.allLabels.formUnion(labels)
        if role == kAXStaticTextRole { result.addStatic(labels) }
        if role == kAXRowRole, let value: String = attribute(node, kAXValueAttribute),
           let first = value.split(whereSeparator: \.isNewline).first {
            result.seatRowValues.insert(normalize(String(first)))
        }
        let namedControls = labels.intersection(controls)
        let picker = (role == kAXPopUpButtonRole || role == kAXMenuButtonRole)
            && labels.contains("Configuration worktree")
        if !namedControls.isEmpty || picker {
            var actions: CFArray?
            _ = AXUIElementCopyActionNames(node, &actions)
            let names = actions as? [String] ?? []
            if picker && (names.contains(kAXPressAction) || names.contains(kAXShowMenuAction)),
               (attribute(node, kAXEnabledAttribute) as Bool?) == true,
               let value: String = attribute(node, kAXValueAttribute) {
                result.worktreePicker = WorktreeSelection(value: value, help: attribute(node, kAXHelpAttribute))
            }
            if role == kAXDisclosureTriangleRole || names.contains("AXExpand") || names.contains("AXCollapse")
                || (role == kAXButtonRole && names.contains(kAXPressAction)) {
                result.controls.formUnion(namedControls)
            }
        }
        let children: [AXUIElement] = attribute(node, kAXChildrenAttribute) ?? []
        pending.append(contentsOf: children.reversed())
    }
    return result
}

private func normalize(_ label: String) -> String {
    label.split(whereSeparator: \.isWhitespace).joined(separator: " ")
}

private func isRefreshLabel(_ label: String) -> Bool {
    let prefix = "Refreshed: "
    guard label.hasPrefix(prefix) else { return false }
    let stamp = String(label.dropFirst(prefix.count))
    guard stamp.hasSuffix("Z") || stamp.hasSuffix("+00:00") else { return false }
    let formatter = ISO8601DateFormatter()
    if formatter.date(from: stamp) != nil { return true }
    formatter.formatOptions.insert(.withFractionalSeconds)
    return formatter.date(from: stamp) != nil
}
