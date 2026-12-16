import SwiftUI

struct TeamDetail: View {
    let team: Team
    let teams: [Team]
    let cli: CLI
    let refreshed, version: String
    @Binding var options: DetailOptions
    let onReceipt: (String) -> Void

    @State private var showingNames = false
    @State private var showingDomains = false
    @State private var showingRepository = false
    @State private var terminal: TerminalSelection?
    @State private var reviewedRoles: [SeatIdentity: String] = [:]
    @State private var observedAliases: [String] = []
    @FocusState private var seatsFocused: Bool

    private var configuration: Configuration? {
        team.configurations?.first { $0.key == options.configuration }
    }

    private var selectedSeat: Seat? {
        team.seats.first { $0.id == options.selectedSeat }
    }

    private var aliases: [String] {
        var values = Set(team.seats.map(\.alias) + observedAliases)
        if let alias = options.seat { values.insert(alias) }
        return values.sorted()
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline) {
                Text(team.repository).font(.title.bold()).textSelection(.enabled)
                    .accessibilityAddTraits(.isHeader).accessibilityValue(team.id)
                Spacer()
                if team.title != team.repository {
                    Text(team.title).foregroundStyle(.secondary).textSelection(.enabled)
                }
            }
            .padding(.horizontal, 8)
            TabView(selection: $options.tab) {
                roster.tabItem { Label("Team", systemImage: "person.2") }.tag(0)
                usage.tabItem { Label("Usage", systemImage: "chart.bar") }.tag(1)
            }
        }
        .padding(12)
        .onAppear {
            if options.configuration == nil {
                let configs = team.configurations ?? []
                options.configuration = configs.first { $0.path == team.worktree }?.key ?? configs.first?.key
            }
            if options.selectedSeat == nil {
                options.selectedSeat = (team.seats.first { $0.configured } ?? team.seats.first)?.id
            }
            if !teams.contains(where: { $0.id == options.compare }) { options.compare = nil }
        }
        .onChange(of: options.configuration) { reviewedRoles.removeAll() }
        .sheet(isPresented: $showingNames) {
            if let configuration, let seat = selectedSeat {
                NamePanel(cli: cli, version: version,
                          target: ["deployment":team.id, "worktree_key":configuration.key, "seat":seat.alias],
                          current: team.launch_names?.first { $0.worktree_key == configuration.key && $0.alias == seat.alias }?.name,
                          report: onReceipt)
            }
        }
        .sheet(isPresented: $showingRepository) {
            if let configuration, let seat = selectedSeat {
                RepositoryPanel(cli: cli, version: version, target: ["deployment":team.id, "worktree_key":configuration.key, "seat":seat.alias])
            }
        }
        .sheet(isPresented: $showingDomains) {
            if let configuration { DomainPanel(cli: cli, version: version, deployment: team.id, configurationKey: configuration.key) }
        }
        .sheet(item: $terminal, onDismiss: { seatsFocused = true }) { target in
            TerminalReview(cli: cli, version: version, target: target, reviewed: { proposal in
                if proposal.worktree_key == options.configuration, let seat = selectedSeat,
                   seat.configured, seat.alias == proposal.seat {
                    reviewedRoles[seat.id] = proposal.role
                }
            }, report: onReceipt)
        }
    }

    private var roster: some View {
        GeometryReader { geometry in
            VStack(alignment: .leading, spacing: 8) {
                teamSummary
                DisclosureGroup("Team details") {
                    ViewThatFits(in: .vertical) {
                        teamFields.fixedSize(horizontal: false, vertical: true)
                        ScrollView { teamFields }
                            .frame(height: geometry.size.height / 3)
                    }
                    .frame(maxHeight: geometry.size.height / 3, alignment: .topLeading)
                    .fixedSize(horizontal: false, vertical: true)
                }
                Divider()
                seatList
            }
            .padding(.top, 8)
            .padding(.horizontal, 8)
        }
    }

    @ViewBuilder private var teamSummary: some View {
        if let configs = team.configurations, !configs.isEmpty {
            Picker("Configuration worktree", selection: $options.configuration) {
                if configuration == nil {
                    Text("Choose a configuration").tag(options.configuration)
                }
                ForEach(configs, id: \.key) { config in
                    let leaf = URL(fileURLWithPath: config.path).lastPathComponent
                    let ambiguous = configs.contains {
                        $0.key != config.key && URL(fileURLWithPath: $0.path).lastPathComponent == leaf
                    }
                    Text(ambiguous || leaf.isEmpty ? config.path : leaf).tag(Optional(config.key))
                }
            }
            .pickerStyle(.menu)
            .accessibilityLabel("Configuration worktree")
            .accessibilityValue(Text(verbatim: configuration?.path ?? "Unavailable"))
            .help(configuration?.path ?? "Choose a configuration")
        }
        if configuration != nil { Button("Network domains…") { showingDomains = true } }
        if configuration != nil, selectedSeat?.configured == true {
            Button("Repository access…") { showingRepository = true }
        }
        ReportField("Coverage", value: team.coverage)
        if let counts = team.counts {
            HStack(spacing: 16) {
                ForEach(["configured", "roots", "bound"], id: \.self) { key in
                    countField(key, counts)
                }
            }
        }
    }

    private var teamFields: some View {
        VStack(alignment: .leading, spacing: 6) {
            ReportField("Deployment ID", value: team.id)
            ReportField("Refreshed", value: refreshed)
            if let configuration {
                ReportField("Configuration path", value: configuration.path)
            }
            if let counts = team.counts {
                ForEach(["forks", "retired", "archived"], id: \.self) { key in
                    countField(key, counts)
                }
            }
        }
        .padding(.vertical, 4)
    }

    private var seatList: some View {
        List(selection: $options.selectedSeat) {
            if options.selectedSeat != nil && selectedSeat == nil {
                Text("Previously selected seat unavailable").selectionDisabled()
            }
            if team.seats.isEmpty {
                Text("No reported seats").foregroundStyle(.secondary).selectionDisabled()
            }
            seatGroup("Configured seats", seats: team.seats.filter(\.configured))
            seatGroup("Other seats", seats: team.seats.filter { !$0.configured })
            if let seat = selectedSeat {
                DisclosureGroup("Selected seat details") {
                    VStack(alignment: .leading, spacing: 6) {
                        ReportField("Seat", value: seat.alias)
                        if let preferences = seat.terminal_preferences { ReportField("Terminal settings", value: preferences.summary) }
                        if let builds = seat.connected_builds { ReportField("Codex", value: builds.summary) }
                        ReportField("Lineage", value: seat.lineage ?? "Unavailable")
                        ReportField("Role", value: seat.role ?? reviewedRoles[seat.id] ?? "Unavailable")
                        if seat.archived == nil && seat.lineage != nil {
                            ReportField("Startup", value: seat.startupSummary)
                        }
                        ReportField("Worktree", value: seat.worktree ?? "Unavailable")
                        ReportField("Bound", value: seat.bound ? "Yes" : "No")
                        ReportField("Fork", value: seat.fork ? "Yes" : "No")
                        ReportField("Configured", value: seat.configured ? "Yes" : "No")
                        if let archived = seat.archived { ReportField("Archived", value: archived ? "Yes" : "No") }
                        if let epoch = seat.epoch { ReportField("Epoch", value: String(epoch)) }
                        if let reason = seat.reason { ReportField("Archive status", value: reason) }
                    }.padding(.vertical, 4)
                }.selectionDisabled()
            }
        }
        .listStyle(.inset)
        .focused($seatsFocused)
        .accessibilityLabel("Team inventory")
        .safeAreaInset(edge: .bottom) {
            if let seat = selectedSeat, seat.configured, configuration != nil {
                HStack {
                    Button { review(seat) } label: {
                        Label("Review terminal for \(seat.alias)…", systemImage: "terminal")
                    }
                    .buttonStyle(.borderedProminent)
                    Button { showingNames = true } label: {
                        Text(team.launch_names?.first { $0.worktree_key == options.configuration && $0.alias == seat.alias }?.name ?? "Name seat…")
                    }.help("Manage launch name")
                    Spacer()
                }.padding(10).background(.bar)
            }
        }
    }

    @ViewBuilder private func seatGroup(_ title: String, seats: [Seat]) -> some View {
        if !seats.isEmpty {
            Section(title) {
                ForEach(seats) { seat in
                    HStack(spacing: 12) {
                        Image(systemName: seat.fork ? "arrow.triangle.branch" : "terminal")
                            .accessibilityHidden(true)
                        VStack(alignment: .leading, spacing: 3) {
                            Text(seat.alias).font(.headline)
                                .accessibilityLabel("\(seat.alias): \(seat.status)")
                            Text("\(seat.role ?? reviewedRoles[seat.id] ?? "Role unavailable") · \(seat.status)")
                                .font(.subheadline).foregroundStyle(.secondary)
                        }
                        Spacer()
                        Menu {
                            actions(for: seat)
                        } label: { Image(systemName: "ellipsis.circle") }
                        .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                        .accessibilityLabel("Actions for \(seat.alias)").help("Actions for \(seat.alias)")
                    }
                    .padding(.vertical, 3)
                    .accessibilityElement(children: .contain)
                    .contentShape(Rectangle())
                    .tag(seat.id)
                    .contextMenu { actions(for: seat) }
                }
            }
        }
    }

    private func countField(_ key: String, _ counts: [String: Int?]) -> some View {
        ReportField(key.capitalized, value: (counts[key] ?? nil).map(String.init) ?? "Unavailable")
    }

    @ViewBuilder private func actions(for seat: Seat) -> some View {
        if seat.configured, configuration != nil {
            Button("Review terminal for \(seat.alias)…") { review(seat) }
        }
        Button("Show usage for \(seat.alias)") {
            options.selectedSeat = seat.id
            options.seat = seat.alias
            options.tab = 1
        }
    }

    private func review(_ seat: Seat) {
        guard seat.configured, let configuration else { return }
        options.selectedSeat = seat.id
        terminal = TerminalSelection(deployment: team.id, key: configuration.key, seat: seat.alias)
    }

    private var usage: some View {
        GeometryReader { geometry in
            let wide = geometry.size.width >= 650
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    let filters = wide ? AnyLayout(HStackLayout(spacing: 20)) : AnyLayout(VStackLayout(alignment: .leading, spacing: 8))
                    filters {
                        Picker("Usage for", selection: $options.seat) {
                            Text("All seats").tag(nil as String?)
                            ForEach(aliases, id: \.self) { Text($0).tag(Optional($0)) }
                        }
                        Picker("Compare with", selection: $options.compare) {
                            Text("None").tag(nil as String?)
                            ForEach(teams.filter { $0.id != team.id }) { other in
                                Text(other.menuTitle(in: teams)).tag(Optional(other.id))
                            }
                        }
                    }
                    let panels = wide ? AnyLayout(HStackLayout(alignment: .top, spacing: 12))
                                      : AnyLayout(VStackLayout(alignment: .leading, spacing: 12))
                    panels {
                        report(for: team, seat: options.seat, observed: { observedAliases = $0 })
                        if let other = teams.first(where: { $0.id == options.compare }) {
                            report(for: other, seat: nil)
                        }
                    }
                }.padding(14)
            }
        }
    }

    private func report(for deployment: Team, seat: String?, observed: @escaping ([String]) -> Void = { _ in }) -> some View {
        GroupBox {
            UsagePanel(cli: cli, deployment: deployment.id, seat: seat, observedSeats: observed)
                .id(ReportKey(deployment: deployment.id, seat: seat))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(6)
        } label: {
            Text("\(deployment.menuTitle(in: teams)) · \(seat ?? "All seats")")
                .font(.headline).textSelection(.enabled)
        }
    }
}

private struct ReportKey: Hashable {
    let deployment: String
    let seat: String?
}

private struct RepositoryPanel: View {
    let cli: CLI
    let version: String
    let target: [String:String]
    @Environment(\.dismiss) private var dismiss
    @State private var control: TerminalControl?
    @State private var view: RepositoryAccessView?
    @State private var review: RepositoryAccessPreview?
    @State private var mode = "read-only"
    @State private var git = false
    @State private var api = false
    @State private var busy = false
    @State private var message = ""

    private func update(_ value: RepositoryAccessView) {
        view = value
        mode = value.next_launch?.mode ?? "read-only"
        git = value.next_launch?.domains.contains("github.com") == true
        api = value.next_launch?.domains.contains("api.github.com") == true
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Repository access").font(.title2.bold())
            if let view {
                Text("\(view.seat) · \(view.worktree) · revision \(view.revision)").textSelection(.enabled)
                Text(view.operator_summary).textSelection(.enabled)
                DisclosureGroup("Git and authentication limits") {
                    ForEach(view.operator_details, id: \.self) { Text($0).textSelection(.enabled) }
                    Text(view.git_limits)
                    Text(view.authentication + " " + view.remote_authorization)
                    Text(view.scope)
                }
                if let review {
                    Text((mode == "adopt" ? "Request on next reconnect: " : "Proposed default: ") + (review.proposal.after?.mode ?? "reset to inherited"))
                    Text("Seat HTTPS hosts: " + (review.proposal.after?.domains.joined(separator: ", ") ?? "none"))
                    HStack {
                        Button("Cancel edit") { finish(review, cancel: true) }
                        Button("Apply") { finish(review, cancel: false) }
                    }
                } else {
                    Picker("Future repository access", selection: $mode) {
                        ForEach(["read-only","workspace-write","development","git-sync","reset","adopt"], id: \.self) { Text($0) }
                    }
                    Toggle("HTTPS Git · github.com", isOn: $git)
                    Toggle("GitHub API · api.github.com", isOn: $api)
                    Button("Preview") {
                        guard let control else { return }
                        busy = true
                        Task {
                            defer { busy = false }
                            do {
                                let writable = mode != "reset" && mode != "read-only"
                                review = try await control.previewAccess(target, mode: mode, git: writable && git, api: writable && api)
                                message = ""
                            } catch { message = error.localizedDescription }
                        }
                    }
                }
            }
            if !message.isEmpty { Text(message) }
            Button("Close") { dismiss() }.disabled(review != nil)
        }
        .padding(20).frame(width: 560).disabled(busy)
        .interactiveDismissDisabled(busy || review != nil)
        .task {
            do {
                let backend = try TerminalControl(cli: cli)
                control = backend
                try await backend.connect(version: version, forDomains: true)
                update(try await backend.seatAccess(target))
            } catch { message = error.localizedDescription }
        }
        .onDisappear { control?.close() }
    }

    private func finish(_ proposal: RepositoryAccessPreview, cancel: Bool) {
        guard let control else { return }
        busy = true
        Task {
            defer { busy = false; review = nil }
            do {
                let receipt = try await control.finishAccess(target, ticket: proposal.ticket, cancel: cancel)
                message = "\(receipt.state.capitalized) · revision \(receipt.revision)"
                update(try await control.seatAccess(target))
            } catch { message = error.localizedDescription }
        }
    }
}

private struct DomainPanel: View {
    let cli: CLI
    let version, deployment, configurationKey: String
    @Environment(\.dismiss) private var dismiss
    @State private var backend: TerminalControl?
    @State private var current: DomainView?
    @State private var preview: DomainPreview?
    @State private var hostname = ""
    @State private var operation = "add"
    @State private var message = ""
    @State private var busy = false

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Network domains").font(.title2.bold())
            if let view = preview?.proposal ?? current {
                Text(view.team + " · " + view.deployment).textSelection(.enabled)
                Text(view.worktree).textSelection(.enabled)
                Text("Desired revision \(view.revision) · " + (view.domains.isEmpty ? "No team grants" : view.domains.joined(separator: ", ")))
                ScrollView {
                    VStack(alignment: .leading) {
                        ForEach(view.actors, id: \.actor) { actor in
                            Text("\(actor.role) · \(actor.actor) · \(actor.status)")
                            Text("Effective revision \(actor.effective_revision.map(String.init) ?? "unknown") · last verified \(actor.last_verified_revision.map(String.init) ?? "unknown") · worker \(actor.worker_build?.version ?? "unknown")")
                            if let removed = actor.retained_after_removal, !removed.isEmpty {
                                Text("Removed grants still loaded: " + removed.joined(separator: ", "))
                            }
                        }
                        Text(view.scope)
                        ForEach(view.project_rule_files, id: \.self) { Text($0) }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
                if let preview {
                    Text("Add: " + (preview.proposal.add ?? []).joined(separator: ", "))
                    Text("Remove: " + (preview.proposal.remove ?? []).joined(separator: ", "))
                    Text("Awaiting verified cold adoption after save: " + ((preview.proposal.pending_actors ?? []).isEmpty ? "no current eligible actors" : (preview.proposal.pending_actors ?? []).joined(separator: ", ")))
                    HStack {
                        Button("Cancel edit") { finish(preview, cancel: true) }
                        Button("Confirm edit") { finish(preview, cancel: false) }
                    }.disabled(busy)
                } else {
                    HStack {
                        Picker("Operation", selection: $operation) { Text("Add").tag("add"); Text("Remove").tag("remove") }
                        TextField("Exact hostname", text: $hostname)
                        Button("Preview") {
                            guard let backend else { return }
                            busy = true
                            Task {
                                defer { busy = false }
                                do {
                                    preview = try await backend.domainPreview(deployment, configurationKey, operation, hostname)
                                    message = ""
                                } catch { message = error.localizedDescription }
                            }
                        }.disabled(hostname.isEmpty || busy)
                    }
                }
            }
            if !message.isEmpty { Text(message).textSelection(.enabled) }
            Button("Close") { dismiss() }.disabled(busy || preview != nil)
        }
        .padding(20).frame(width: 560, height: 440)
        .interactiveDismissDisabled(busy || preview != nil)
        .task {
            do {
                let connection = try TerminalControl(cli: cli)
                backend = connection
                try await connection.connect(version: version, forDomains: true)
                current = try await connection.domainList(deployment, configurationKey)
            } catch { message = error.localizedDescription }
        }
        .onDisappear { backend?.close() }
    }

    private func finish(_ proposal: DomainPreview, cancel: Bool) {
        guard let backend, !busy else { return }
        busy = true
        Task {
            defer { busy = false }
            do {
                let receipt = try await backend.finishDomains(proposal, cancel: cancel)
                message = "\(receipt.state.capitalized) · revision \(receipt.revision)"
                preview = nil
                hostname = ""
                current = try await backend.domainList(deployment, configurationKey)
            } catch { preview = nil; message = error.localizedDescription }
        }
    }
}


private struct NamePanel: View {
    let cli: CLI
    let version: String
    let target: [String:String]
    let current: String?
    let report: (String) -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var control: TerminalControl?
    @State private var text = ""
    @State private var preview: NamePreview?
    @State private var receipt: FamilyRefresh?
    @State private var busy = false
    @State private var errorMessage = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Launch name").font(.title2.bold())
            if let receipt {
                ScrollView {
                    Text(verbatim: receipt.description).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                }.frame(height: 330)
                HStack {
                    if receipt.phase == "preview", let review = receipt.review {
                        Button("Request owner handoff") { refresh("request", review) }
                    }
                    if receipt.phase == "review", let token = receipt.confirmation {
                        Button("Confirm replacement") { refresh("confirm", token) }.buttonStyle(.borderedProminent)
                    }
                    if receipt.phase == "verified", let token = receipt.confirmation {
                        Button("Finish verified transfer") { refresh("confirm", token) }
                    }
                    if ["waiting","review"].contains(receipt.phase) || receipt.cancellable == true, let op = receipt.operation {
                        Button("Cancel refresh") { refresh("cancel", op) }
                    }
                    if ["ready","cancelled"].contains(receipt.phase) {
                        Button("Review new refresh") { refresh("preview") }
                    }
                    Button("Read progress") { refresh("status") }
                }
            } else if let preview {
                let p = preview.proposal
                Text("\(p.identity.alias) · \(p.identity.provider) · \(p.identity.checkout)").textSelection(.enabled)
                Text(p.settings.keys.sorted().compactMap { p.settings[$0] ?? nil }.joined(separator: " · "))
                if p.action == "unlink" {
                    Text("Remove \(p.name) from this Mac’s shortcuts. Keep the seat and its history.")
                } else {
                    Text("harness team launch \(p.destination)").font(.body.monospaced()).textSelection(.enabled)
                }
                Button("Confirm " + p.action) { apply(preview) }.buttonStyle(.borderedProminent)
            } else {
                if let current {
                    Text("Current name · \(current)")
                    Button("Team refresh and progress") { refresh("status") }
                }
                TextField("Unique launch name", text: $text)
                HStack {
                    Button("Preview") { review(current == nil ? "name" : "rename") }.disabled(text.isEmpty)
                    if current != nil { Button("Review unlink") { review("unlink") } }
                }
            }
            if !errorMessage.isEmpty { Text(errorMessage).foregroundStyle(.secondary) }
            Button(receipt == nil ? "Cancel" : "Close") { dismiss() }.keyboardShortcut(.cancelAction)
        }.padding(20).frame(width: receipt == nil ? 490 : 640).disabled(busy)
        .interactiveDismissDisabled(busy)
        .onDisappear { control?.close() }
    }

    private func refresh(_ action: String, _ ticket: String? = nil) {
        guard let current, !busy else { return }
        busy = true
        Task {
            defer { busy = false }
            do {
                control?.close()
                let c = try TerminalControl(cli: cli)
                control = c
                try await c.connect(version: version, forDomains: true)
                receipt = try await c.familyRefresh(target, name: current, action: action, ticket: ticket)
                errorMessage = ""
            } catch {
                receipt = nil
                errorMessage = error.localizedDescription
            }
        }
    }

    private func review(_ action: String) {
        busy = true
        Task {
            defer { busy = false }
            do {
                control?.close()
                let c = try TerminalControl(cli: cli)
                control = c
                try await c.connect(version: version, forDomains: true)
                preview = try await c.previewName(target, action: action, name: current ?? text, new: text)
                errorMessage = ""
            } catch { errorMessage = error.localizedDescription }
        }
    }

    private func apply(_ value: NamePreview) {
        guard let control else { return }
        busy = true
        Task {
            defer { busy = false }
            do {
                let receipt = try await control.applyName(target, ticket: value.ticket)
                report("Launch shortcut \(receipt.state) · revision \(receipt.revision)")
                dismiss()
            } catch {
                preview = nil
                errorMessage = error.localizedDescription
            }
        }
    }
}
