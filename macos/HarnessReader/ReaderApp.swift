import SwiftUI
import AppKit

@main
struct HarnessReaderApp: App {
    @NSApplicationDelegateAdaptor(ReaderDelegate.self) var delegate

    @StateObject private var workspace = SetupSession()

    var body: some Scene {
        Window("Harness Teams", id: "teams") { ReaderWindow(workspace: workspace) }
            .defaultSize(width: 980, height: 680)
    }
}

final class ReaderDelegate: NSObject, NSApplicationDelegate {
    func applicationWillTerminate(_ notification: Notification) {
        ReadProcesses.shared.shutDown()
    }
}

private struct ReaderWindow: View {
    @ObservedObject var workspace: SetupSession
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage("cliPath") private var path = ""
    @AppStorage("stateHome") private var stateHome = ProcessInfo.processInfo.environment["XDG_STATE_HOME"] ?? ""
    @State private var refresh = UUID()
    @State private var settings = false
    @State private var setup = false
    @State private var actions = false
    @State private var help = false
    @State private var query = ""
    @State private var previous: CLI?
    @State private var loading = false
    @State private var verified: (CLI, String, Inventory)?
    @FocusState private var focus: WindowFocus?
    private enum WindowFocus { case chooseCLI, connection, refresh, actions }
    @State private var selection: String?
    @State private var options = DetailOptions()
    @State private var cli: CLI?
    @State private var inventory: Inventory?
    @State private var version = ""
    @State private var terminalReceipt: String?
    @State private var error: String?

    var body: some View {
        GeometryReader { bounds in
            let narrow = bounds.size.width < 780
            HStack(spacing: 0) {
                if !narrow {
                    VStack(alignment: .leading, spacing: 6) {
                        Label("Teams", systemImage: "leaf").foregroundStyle(.green)
                            .font(.headline).padding(.horizontal, 14).padding(.top, 16)
                        let teams = inventory?.teams ?? []
                        List(teams, selection: teamSelection) { team in
                            VStack(alignment: .leading, spacing: 3) {
                                Text(team.repository).font(.headline)
                                if let links = team.launch_names, !links.isEmpty {
                                    Text(links.map(\.name).joined(separator: " · ")).font(.caption).foregroundStyle(.secondary)
                                }
                                if team.title != team.repository {
                                    Text(team.title).font(.subheadline).foregroundStyle(.secondary)
                                }
                                if team.needsIdentifier(in: teams) {
                                    Text(team.id).font(.caption.monospaced()).lineLimit(2)
                                }
                            }
                            .padding(.vertical, 4)
                            .tag(team.id)
                            .help(team.id)
                            .contextMenu {
                                Button("Inspect team") { select(team.id) }
                                Button("Find actions…") { actions = true }
                            }
                            .accessibilityLabel(team.menuTitle(in: teams))
                        }
                        .disabled(loading || error != nil)
                        .listStyle(.sidebar)
                        .accessibilityLabel("Teams")
                    }
                    .frame(width: 200)
                    .background(.bar)
                    Divider()
                }
                VStack(spacing: 0) {
                    if narrow, let teams = inventory?.teams, !teams.isEmpty {
                        Picker("Team", selection: teamSelection) {
                            if !teams.contains(where: { $0.id == selection }) {
                                Text("Choose a team").tag(selection)
                            }
                            ForEach(teams) { team in
                                Text(team.menuTitle(in: teams)).tag(Optional(team.id))
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .disabled(loading || error != nil)
                        .padding(.horizontal, 16).padding(.vertical, 8)
                        Divider()
                    }
                    detail.frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
        }
        .frame(minWidth: 550, minHeight: 400)
        .safeAreaInset(edge: .bottom) {
            if let terminalReceipt {
                HStack {
                    Text(terminalReceipt).textSelection(.enabled)
                    Spacer()
                    Button("Dismiss") {
                        self.terminalReceipt = nil
                        focus = .refresh
                    }
                }.padding(8)
            }
        }
        .transaction { transaction in
            if reduceMotion {
                transaction.animation = nil
                transaction.disablesAnimations = true
            }
        }
        .navigationSubtitle(loading ? "Refreshing…" : error == nil ? version : "Offline")
        .sheet(isPresented: $actions, onDismiss: { focus = .actions }) {
            VStack(alignment: .leading, spacing: 12) {
                Text("Find teams and actions").font(.title2.bold())
                TextField("Search by team or goal", text: $query)
                List {
                    Section("Actions") {
                        if let team = inventory?.teams.first(where: { $0.id == selection }), error == nil, !loading {
                            if matches("Team roster seat inspector terminal launch resume repository access network domains") {
                                Button("Inspect seats and terminal controls") {
                                    options.tab = 0
                                    actions = false
                                }.help(team.title)
                            }
                            if matches("Usage comparison reports tokens") {
                                Button("Show usage") { options.tab = 1; actions = false }
                            }
                        }
                        if matches("Setup workspace initialize checkout save templates trust") {
                            Button("Workspace setup…") { actions = false; setup = true }.disabled(workspace.recovery == nil && (cli == nil || loading || error != nil))
                            if cli == nil { Text("Connect a compatible client first.").font(.caption) }
                        }
                        if matches("Update change client state directory connect") {
                            Button("Connection…") { actions = false; settings = true }
                        }
                        if matches("Reconnect refresh retry") {
                            Button("Reconnect") { actions = false; reload() }.disabled(path.isEmpty || loading)
                        }
                        if matches("Help recovery missing client") { Button("Help") { actions = false; help = true } }
                    }
                    let teams = inventory?.teams ?? []
                    Section(error == nil && !loading ? "Inspect a team" : "Last read • stale") {
                        ForEach(teams.filter { matches($0.menuTitle(in: teams)) }) { team in
                            Button(team.menuTitle(in: teams)) { select(team.id); actions = false }
                                .disabled(loading || error != nil)
                        }
                    }
                }
                Button("Close") { actions = false }.keyboardShortcut(.cancelAction)
            }.padding().frame(width: 430, height: 360)
        }
        .sheet(isPresented: $setup, onDismiss: { focus = .actions; reload() }) {
            VStack {
                if let confirmed = workspace.recovered {
                    VStack(alignment: .leading, spacing: 14) {
                        Label("Original receipt confirmed", systemImage: "checkmark.circle").font(.headline)
                        Text(verbatim: confirmed).textSelection(.enabled)
                        Text("Close this sheet. Check Connection, then reopen Workspace setup and choose a checkout for any new work.")
                        Button("Done") { setup = false }.keyboardShortcut(.defaultAction)
                    }.padding(20).frame(width: 420)
                } else if let destination = workspace.destination(
                    connected: loading || error != nil ? nil : cli, version: version
                ) {
                    Workspace(model: workspace, destination: destination)
                } else {
                    VStack {
                        Text("Check Connection before opening setup.")
                        Button("Done") { setup = false }
                    }.padding()
                }
            }
            .onDisappear { workspace.dismissSheet() }
        }
        .sheet(isPresented: $help) {
            VStack(alignment: .leading, spacing: 14) {
                Label("Harness Teams", systemImage: "leaf").font(.title.bold())
                Text("Connection selects a trusted local Harness executable and private workspace. Use your original installer to update, then browse to the new client. Reconnect checks the build and rereads teams.")
                Text("Use Workspace setup to review a Git checkout or save a template. Trust and approvals stay in the native client. Choose a team for seat details, usage and terminal controls.")
                Text("If a reply is missing, reopen the original checkout and read its latest receipt. Keep pending work with the original owner. Never confirm a second time to check status.")
                Button("Done") { help = false }.keyboardShortcut(.cancelAction)
            }.padding(24).frame(width: 430)
        }
        .toolbar {
            Button { query = ""; actions = true } label: { Label("Find actions", systemImage: "magnifyingglass") }
                .focused($focus, equals: .actions).keyboardShortcut("k")
            Menu {
                Button("Workspace setup…") { setup = true }.disabled(workspace.recovery == nil && (cli == nil || loading || error != nil))
                Button("Connection…") { settings = true }
                Button("Help and recovery") { help = true }
            } label: { Label("Workspace", systemImage: "ellipsis.circle") }
            Button { reload() } label: { Label("Refresh", systemImage: "arrow.clockwise") }
                .focused($focus, equals: .refresh).labelStyle(.titleAndIcon).keyboardShortcut("r").disabled(path.isEmpty || loading)
            Button { settings = true } label: { Label("Connection", systemImage: "slider.horizontal.3") }
                .focused($focus, equals: .connection).labelStyle(.titleAndIcon).keyboardShortcut(",")
        }
        .sheet(isPresented: $settings, onDismiss: { focus = path.isEmpty ? .chooseCLI : .connection }) {
            ConnectionForm(path: path, state: stateHome, version: version, previous: previous) { client, build, result in
                let newPath = client.executable.path, newState = client.stateHome ?? ""
                verified = (client, build, result)
                if path != newPath || stateHome != newState {
                    previous = cli ?? previous
                    inventory = nil
                    cli = nil
                    version = ""
                    select(nil)
                }
                path = newPath
                stateHome = newState
                reload()
            }
        }
        .task(id: refresh) {
            let request = refresh
            loading = !path.isEmpty
            defer { if request == refresh { loading = false } }
            guard !path.isEmpty else { return }
            do {
                let client: CLI, identity: String, result: Inventory
                if let checked = verified {
                    verified = nil
                    (client, identity, result) = checked
                    try client.verifyClient()
                } else {
                    client = try cli ?? CLI(path: path, stateHome: stateHome)
                    identity = try await client.version()
                    result = try await client.inventory()
                }
                try Task.checkCancellation()
                guard request == refresh else { return }
                cli = client
                version = identity
                inventory = result
                if selection == nil {
                    select(result.teams.first?.id)
                }
            } catch {
                guard !Task.isCancelled, request == refresh else { return }
                self.error = error.localizedDescription
            }
        }
    }

    private func matches(_ title: String) -> Bool {
        query.isEmpty || title.localizedCaseInsensitiveContains(query)
    }

    private var teamSelection: Binding<String?> {
        Binding(get: { selection }, set: { id in
            if let id { select(id) }
        })
    }

    @ViewBuilder private var detail: some View {
        if path.isEmpty {
            ContentUnavailableView {
                Label("Connect to Harness", systemImage: "terminal")
            } actions: {
                Button("Choose CLI") { settings = true }.focused($focus, equals: .chooseCLI)
            }
        } else if loading {
            ProgressView(inventory == nil ? "Reading Teams" : "Refreshing • previous list is stale")
        } else if let error {
            ContentUnavailableView {
                Label("Teams unavailable", systemImage: "exclamationmark.circle")
            } description: {
                Text(error)
                if let inventory { Text("Stale list • last read " + inventory.refreshed_at) }
            } actions: {
                Button("Reconnect") { reload() }
                Button("Change client…") { settings = true }
            }
        } else if let inventory, let cli {
            if let team = inventory.teams.first(where: { $0.id == selection }) {
                TeamDetail(team: team, teams: inventory.teams, cli: cli,
                           refreshed: inventory.refreshed_at, version: version, options: $options) { receipt in
                    terminalReceipt = receipt
                    reload()
                }
                    .id(DetailKey(id: team.id, refresh: refresh))
            } else {
                ContentUnavailableView {
                    Label(selection != nil ? "Selected team unavailable" : "No registered teams", systemImage: "person.2")
                } description: {
                    Text("Choose a team or initialize a trusted checkout.")
                } actions: { Button("Workspace setup…") { setup = true } }
            }
        } else { ProgressView("Reading Teams") }
    }

    private func select(_ id: String?) {
        guard selection != id else { return }
        selection = id
        options = DetailOptions()
    }

    private func reload() {
        error = nil
        loading = !path.isEmpty
        refresh = UUID()
    }
}

private struct DetailKey: Hashable {
    let id: String
    let refresh: UUID
}

struct DetailOptions {
    var selectedSeat: SeatIdentity?
    var tab = 0
    var seat: String?
    var compare: String?
    var configuration: String?
}

private struct ConnectionForm: View {
    @Environment(\.dismiss) private var dismiss
    @State var path: String
    @State var state: String
    @State private var invalidDirectory = false
    let version: String
    let previous: CLI?
    @State private var checking = false
    @State private var inspected: (CLI, String, Inventory, String, String)?
    @State private var failure: String?
    @State private var probe: Task<Void, Never>?
    let apply: (CLI, String, Inventory) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Label("Connection", systemImage: "slider.horizontal.3").font(.title2.bold())
            Text("Choose only a trusted installation. Update using its installer, then reconnect here.")
            let choices = [NSHomeDirectory() + "/.local/bin/harness", "/opt/homebrew/bin/harness", "/usr/local/bin/harness"]
            ForEach(choices.filter { FileManager.default.isExecutableFile(atPath: $0) }, id: \.self) { item in
                Button(item) { path = item }
            }
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    Text("Harness executable")
                    Spacer()
                    Button("Browse…") {
                        let panel = NSOpenPanel()
                        panel.canChooseDirectories = false
                        if panel.runModal() == .OK, let file = panel.url { path = file.path }
                    }
                }
                TextField("Absolute executable path", text: $path)
                    .accessibilityLabel("Harness executable")
                    .help(path.isEmpty ? "Choose an installed Harness executable." : path)
            }
            VStack(alignment: .leading, spacing: 4) {
                HStack {
                    Text("State directory")
                    Spacer()
                    Button("Choose or create…") {
                        let panel = NSOpenPanel()
                        panel.canChooseDirectories = true
                        panel.canChooseFiles = false
                        panel.canCreateDirectories = true
                        if panel.runModal() == .OK {
                            inspected = nil
                            failure = nil
                            let folder = physicalDirectory(panel.url)
                            invalidDirectory = folder == nil
                            state = folder ?? ""
                        }
                    }.disabled(checking)
                }
                TextField(invalidDirectory ? "Choose a directory" : "Platform default", text: Binding(
                    get: { state }, set: { state = $0; invalidDirectory = false }
                ))
                    .accessibilityLabel("State directory")
                    .help("Leave empty to use the Harness platform default.")
                if invalidDirectory {
                    Text("Cannot resolve this folder. Choose an accessible state directory.")
                    Button("Use platform default") { invalidDirectory = false }
                }
            }
            if !version.isEmpty { ReportField("Connected CLI", value: version) }
            if let previous {
                Button("Use previous client and workspace") {
                    path = previous.executable.path
                    state = previous.stateHome ?? ""
                    invalidDirectory = false
                }
            }
            if let inspected, inspected.3 == path, inspected.4 == state {
                Text("Verified \(inspected.1) • \(inspected.2.teams.count) teams")
                Text(verbatim: inspected.0.executable.path).font(.caption.monospaced())
                    .lineLimit(2).truncationMode(.middle)
            }
            if let failure { Text(failure).fixedSize(horizontal: false, vertical: true) }
            if checking { ProgressView("Verifying installation…") }
            Divider()
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button(inspected?.3 == path && inspected?.4 == state ? "Connect" : "Check client") {
                    if let checked = inspected, checked.3 == path, checked.4 == state {
                        do {
                            try checked.0.verifyClient()
                            apply(checked.0, checked.1, checked.2)
                            dismiss()
                        } catch {
                            inspected = nil
                            failure = error.localizedDescription
                        }
                        return
                    }
                    let requested = path, workspace = state
                    checking = true
                    failure = nil
                    probe = Task {
                        defer { checking = false }
                        do {
                            let client = try CLI(path: requested, stateHome: workspace)
                            let build = try await client.version()
                            let result = try await client.inventory()
                            try Task.checkCancellation()
                            guard path == requested, state == workspace else { return }
                            inspected = (client, build, result, requested, workspace)
                        } catch {
                            failure = "Cannot read Teams. Check the executable, workspace permissions and client version."
                        }
                    }
                }.keyboardShortcut(.defaultAction).disabled(path.isEmpty || checking || invalidDirectory)
            }
        }.padding(20).frame(width: 490)
            .onChange(of: path) { inspected = nil }
            .onChange(of: state) { inspected = nil }
            .onDisappear { probe?.cancel() }
    }
}
