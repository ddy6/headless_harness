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
        if args == ["--self-test"] { try checkGroupingDetection(); return }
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
        var missing = ["A visible Harness Teams window"]
        repeat {
            let windows: [AXUIElement] = attribute(root, kAXWindowsAttribute) ?? []
            let visibleWindows = windows.filter { (attribute($0, kAXMinimizedAttribute) as Bool?) != true }
            if visibleWindows.count == 1, let window = visibleWindows.first {
                let snapshot = try inspect(window, expected: expected, deadline: ContinuousClock.now + .seconds(2))
                missing = expected.missing(from: snapshot)
                if missing.isEmpty {
                    print("PASS \(args[1]) · \(expected.rows.count) labeled rows · \(expected.controls.count) disclosures · UTC refresh")
                    return
                }
            }
            Thread.sleep(forTimeInterval: 0.1)
        } while ContinuousClock.now < deadline
        throw CheckFailure("Missing from the selected window:\n  " + missing.joined(separator: "\n  "))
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
        print("PASS grouping predicate · grouped/nameless values rejected · separate labels and counts verified")
    }
}

private struct CheckFailure: Error, CustomStringConvertible {
    let description: String
    init(_ message: String) { description = message }
}

private struct DesktopUnavailable: Error { let message: String }

private struct SeenLabels {
    var staticLabels: [String: Int] = [:]
    var allLabels: Set<String> = []
    var controls: Set<String> = []

    mutating func addStatic(_ labels: Set<String>) {
        for label in labels { staticLabels[label, default: 0] += 1 }
    }
}

private struct Expectations {
    let rows: [String]
    let controls: Set<String>
    let deployment: String

    init(rows: [String], controls: Set<String> = [], deployment: String) {
        self.rows = rows
        self.controls = controls
        self.deployment = deployment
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
            } + team.seats.map { "\($0.alias): \($0.status)" }
            self.init(rows: rows, deployment: deployment)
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
        if !observed.allLabels.contains(deployment) && observed.staticLabels[deployment] == nil {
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
        let namedControls = labels.intersection(controls)
        if !namedControls.isEmpty {
            var actions: CFArray?
            _ = AXUIElementCopyActionNames(node, &actions)
            let names = actions as? [String] ?? []
            if role == kAXDisclosureTriangleRole || names.contains(kAXPressAction)
                || names.contains("AXExpand") || names.contains("AXCollapse") {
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
