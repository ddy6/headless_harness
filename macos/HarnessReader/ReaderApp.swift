import SwiftUI
import AppKit

@main
struct HarnessReaderApp: App {
    @NSApplicationDelegateAdaptor(ReaderDelegate.self) var delegate

    var body: some Scene {
        Window("Harness Teams", id: "teams") { ReaderWindow() }
            .defaultSize(width: 980, height: 680)
    }
}

final class ReaderDelegate: NSObject, NSApplicationDelegate {
    func applicationWillTerminate(_ notification: Notification) {
        ReadProcesses.shared.shutDown()
    }
}

private struct ReaderWindow: View {
    @AppStorage("cliPath") private var path = ""
    @AppStorage("stateHome") private var stateHome = ProcessInfo.processInfo.environment["XDG_STATE_HOME"] ?? ""
    @State private var refresh = UUID()
    @State private var settings = false
    @State private var selection: String?
    @State private var options = DetailOptions()
    @State private var cli: CLI?
    @State private var inventory: Inventory?
    @State private var version = ""
    @State private var terminalReceipt: String?
    @State private var error: String?

    var body: some View {
        NavigationSplitView {
            List(selection: Binding<String?>(get: { selection }, set: { select($0) })) {
                ForEach(inventory?.teams ?? []) { team in
                    VStack(alignment: .leading) {
                        Text(team.title)
                        Text(team.repository).foregroundStyle(.secondary)
                        Text(team.id).font(.caption2).foregroundStyle(.secondary)
                    }.tag(team.id)
                }
            }.navigationTitle("Teams")
        } detail: {
            if path.isEmpty {
                ContentUnavailableView {
                    Label("Connect to Harness", systemImage: "terminal")
                } actions: { Button("Choose CLI") { settings = true } }
            } else if let error {
                ContentUnavailableView("Teams unavailable", systemImage: "exclamationmark.circle",
                                       description: Text(error))
            } else if let inventory, let cli {
                if let team = inventory.teams.first(where: { $0.id == selection }) {
                    TeamDetail(team: team, teams: inventory.teams, cli: cli,
                               refreshed: inventory.refreshed_at, version: version, options: $options) { receipt in
                        terminalReceipt = receipt
                        reload()
                    }
                        .id(DetailKey(id: team.id, refresh: refresh))
                } else {
                    ContentUnavailableView(inventory.teams.isEmpty ? "No registered teams" : "Select a team",
                                           systemImage: "person.2")
                }
            } else { ProgressView("Reading Teams") }
        }
        .frame(minWidth: 550, minHeight: 400)
        .safeAreaInset(edge: .bottom) {
            if let terminalReceipt {
                HStack {
                    Text(terminalReceipt).textSelection(.enabled)
                    Spacer()
                    Button("Dismiss") { self.terminalReceipt = nil }
                }.padding(8)
            }
        }
        .navigationSubtitle(version)
        .toolbar {
            Button { reload() } label: { Label("Refresh", systemImage: "arrow.clockwise") }
                .keyboardShortcut("r").disabled(path.isEmpty)
            Button { settings = true } label: { Label("Connection", systemImage: "slider.horizontal.3") }
        }
        .sheet(isPresented: $settings) {
            ConnectionForm(path: path, state: stateHome) { newPath, newState in
                path = newPath
                stateHome = newState
                select(nil)
                reload()
            }
        }
        .task(id: refresh) {
            let request = refresh
            guard !path.isEmpty else { return }
            do {
                let client = try CLI(path: path, stateHome: stateHome)
                let identity = try await client.version()
                let result = try await client.inventory()
                try Task.checkCancellation()
                guard request == refresh else { return }
                cli = client
                version = identity
                inventory = result
                if !result.teams.contains(where: { $0.id == selection }) {
                    select(result.teams.first?.id)
                }
            } catch {
                guard !Task.isCancelled, request == refresh else { return }
                self.error = error.localizedDescription
            }
        }
    }

    private func select(_ id: String?) {
        guard selection != id else { return }
        selection = id
        options = DetailOptions()
    }

    private func reload() {
        inventory = nil
        cli = nil
        error = nil
        version = ""
        refresh = UUID()
    }
}

private struct DetailKey: Hashable {
    let id: String
    let refresh: UUID
}

private struct DetailOptions {
    var tab = 0
    var seat: String?
    var compare: String?
    var configuration: String?
}

private struct ConnectionForm: View {
    @Environment(\.dismiss) private var dismiss
    @State var path: String
    @State var state: String
    let apply: (String, String) -> Void

    var body: some View {
        Form {
            TextField("Installed Harness executable", text: $path)
            Button("Browse…") {
                let panel = NSOpenPanel()
                panel.canChooseDirectories = false
                if panel.runModal() == .OK, let file = panel.url { path = file.path }
            }
            TextField("State directory (optional)", text: $state)
                .help("Leave empty to use the Harness platform default.")
            HStack {
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Connect") { apply(path, state); dismiss() }
                    .keyboardShortcut(.defaultAction).disabled(path.isEmpty)
            }
        }.padding(24).frame(minWidth: 470)
    }
}

private struct TeamDetail: View {
    let team: Team
    let teams: [Team]
    let cli: CLI
    let refreshed, version: String
    @Binding var options: DetailOptions
    let onReceipt: (String) -> Void
    @State private var terminal: TerminalSelection?
    @State private var observedAliases: [String] = []

    private var aliases: [String] {
        var values = Set(team.seats.map(\.alias) + observedAliases)
        if let current = options.seat { values.insert(current) }
        return values.sorted()
    }

    var body: some View {
        TabView(selection: $options.tab) {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    Text(team.title).font(.title)
                    Text(team.id).font(.callout.monospaced()).textSelection(.enabled)
                    ReportField("Coverage", value: team.coverage)
                    ReportField("Refreshed", value: refreshed)
                    if let configs = team.configurations, !configs.isEmpty {
                        Picker("Configuration worktree", selection: $options.configuration) {
                            ForEach(configs, id: \.key) { config in
                                Text(config.path).tag(Optional(config.key))
                            }
                        }.onAppear {
                            if !configs.contains(where: { $0.key == options.configuration }) {
                                options.configuration = configs.first(where: { $0.path == team.worktree })?.key ?? configs.first?.key
                            }
                        }
                    }
                    if let counts = team.counts {
                        ForEach(["configured", "roots", "bound", "forks", "retired", "archived"], id: \.self) { key in
                            ReportField(key.capitalized, value: (counts[key] ?? nil).map(String.init) ?? "Unavailable")
                        }
                    }
                    Divider()
                    Text("Seats").font(.headline)
                    ForEach(Array(team.seats.enumerated()), id: \.offset) { _, item in
                        VStack(alignment: .leading) {
                            ReportField(item.alias, value: item.status)
                            if let lineage = item.lineage { Text(lineage).font(.caption.monospaced()) }
                            if let path = item.worktree { Text(path).font(.caption).foregroundStyle(.secondary) }
                        }
                        .accessibilityElement(children: .contain)
                        if let key = options.configuration, item.configured {
                            Button("Review terminal for " + item.alias) {
                                terminal = TerminalSelection(deployment: team.id, key: key, seat: item.alias)
                            }
                        }
                    }
                }
                .accessibilityElement(children: .contain)
                .padding()
            }.tabItem { Label("Team", systemImage: "person.2") }.tag(0)
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    Picker("Usage for", selection: $options.seat) {
                        Text("All seats").tag(nil as String?)
                        ForEach(aliases, id: \.self) {
                            Text($0).tag(Optional($0))
                        }
                    }
                    UsagePanel(cli: cli, deployment: team.id, seat: options.seat) { observedAliases = $0 }
                        .id(options.seat)
                    Divider()
                    Picker("Compare with team", selection: $options.compare) {
                        Text("None").tag(nil as String?)
                        ForEach(teams.filter { $0.id != team.id }) {
                            Text("\($0.title) · \($0.id)").tag(Optional($0.id))
                        }
                    }
                    if let compare = options.compare {
                        UsagePanel(cli: cli, deployment: compare, seat: nil).id(compare)
                    }
                }.padding()
            }.tabItem { Label("Usage", systemImage: "chart.bar") }.tag(1)
        }.padding(8)
        .sheet(item: $terminal) { target in
            TerminalReview(cli: cli, version: version, target: target, report: onReceipt)
        }
    }
}
