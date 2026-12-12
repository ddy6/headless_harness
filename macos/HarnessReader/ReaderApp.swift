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
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage("cliPath") private var path = ""
    @AppStorage("stateHome") private var stateHome = ProcessInfo.processInfo.environment["XDG_STATE_HOME"] ?? ""
    @State private var refresh = UUID()
    @State private var settings = false
    @FocusState private var focus: WindowFocus?
    private enum WindowFocus { case chooseCLI, connection, refresh }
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
                        Label("Teams", systemImage: "person.2")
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
                            .accessibilityLabel(team.menuTitle(in: teams))
                        }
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
                            ForEach(teams) { team in
                                Text(team.menuTitle(in: teams)).tag(Optional(team.id))
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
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
        .navigationSubtitle(version)
        .toolbar {
            Button { reload() } label: { Label("Refresh", systemImage: "arrow.clockwise") }
                .focused($focus, equals: .refresh).labelStyle(.titleAndIcon).keyboardShortcut("r").disabled(path.isEmpty)
            Button { settings = true } label: { Label("Connection", systemImage: "slider.horizontal.3") }
                .focused($focus, equals: .connection).labelStyle(.titleAndIcon).keyboardShortcut(",")
        }
        .sheet(isPresented: $settings, onDismiss: { focus = path.isEmpty ? .chooseCLI : .connection }) {
            ConnectionForm(path: path, state: stateHome, version: version) { newPath, newState in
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
    let version: String
    let apply: (String, String) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Label("Connection", systemImage: "slider.horizontal.3").font(.title2.bold())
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
                Text("State directory")
                TextField("Platform default", text: $state)
                    .accessibilityLabel("State directory")
                    .help("Leave empty to use the Harness platform default.")
            }
            if !version.isEmpty { ReportField("Connected CLI", value: version) }
            Divider()
            HStack {
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Connect") { apply(path, state); dismiss() }
                    .keyboardShortcut(.defaultAction).disabled(path.isEmpty)
            }
        }.padding(20).frame(width: 490)
    }
}
