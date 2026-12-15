import SwiftUI

@MainActor final class Desk: ObservableObject {
    let mode: Arrangement
    private var samples: [Int: Rehearsal] = [:]
    @Published var index = 1
    @Published var finder = false
    var model: Rehearsal { samples[index]! }
    init() {
        let count = Grove.startupSize(CommandLine.arguments)
        mode =
            Bundle.main.object(forInfoDictionaryKey: "Arrangement") as? String == "Wheel" ? .wheel : .outline
        index = Grove.sizes.firstIndex(of: count)!
        samples[index] = Rehearsal(size: count)
    }
    func choose(_ row: Int) {
        guard model.review == nil else { return }
        finder = false
        if samples[row] == nil { samples[row] = Rehearsal(size: Grove.sizes[row]) }
        index = row
    }
}

@main struct Prototype: App {
    @StateObject private var desk = Desk()
    var body: some Scene {
        Window("Harness Teams · \(desk.mode.rawValue) · Simulation", id: "sample") {
            Workspace(desk: desk, model: desk.model)
                .frame(minWidth: 510, minHeight: 520)
        }.defaultSize(width: 980, height: 640)
            .commands {
                CommandGroup(replacing: .newItem) {}
                WorkspaceCommands(desk: desk, model: desk.model)
            }
    }
}

struct WorkspaceCommands: Commands {
    @ObservedObject var desk: Desk
    @ObservedObject var model: Rehearsal
    var body: some Commands {
        CommandMenu("Navigate") {
            Button("Find Team…") { desk.finder = true }.keyboardShortcut("f")
            Button("Back") { model.history(previous: true) }.keyboardShortcut("[").disabled(
                !model.canGoBack)
            Button("Forward") { model.history(previous: false) }.keyboardShortcut("]").disabled(
                !model.canGoForward)
            Button("Needs Decision") { if let team = model.attention { model.select(team.root) } }
                .keyboardShortcut("b")
            Divider()
            Button("Toggle Pin") { model.pin(model.current.id) }.keyboardShortcut(
                "p", modifiers: [.option, .command])
            Button("Show or Hide Child") { model.toggleChild() }.keyboardShortcut("d")
            Button("Previous Terminal") { model.pickTerminal(-1) }.keyboardShortcut(
                "[", modifiers: [.command, .option])
            Button("Next Terminal") { model.pickTerminal(1) }.keyboardShortcut(
                "]", modifiers: [.command, .option])
            Button("Previous Team") { model.step(-1) }.keyboardShortcut(
                .leftArrow, modifiers: [.option, .command])
            Button("Next Team") { model.step(1) }.keyboardShortcut(
                .rightArrow, modifiers: [.option, .command])
            ForEach(0..<4, id: \.self) { offset in
                let leaf = model.current.members[offset]
                Button("Inspect \(leaf.role) G\(leaf.generation)") { model.select(leaf) }
                    .keyboardShortcut(KeyEquivalent(Character(String(offset + 1))))
                    .disabled(model.unavailable)
            }
            Divider()
            Button("Focus Terminal") {
                model.showTerminal(model.selected)
            }.keyboardShortcut("t").disabled(!model.allowsAction || model.terminal(model.selected) == nil)
            Button("Review Resume…") { model.inspectResume(model.selected) }.keyboardShortcut("r")
                .disabled(!model.canResume(model.selected))
            Button("Leave Terminal") { model.dismissTerminal() }.keyboardShortcut(
                "w", modifiers: [.command, .shift]
            )
            .disabled(model.focus == nil)
            Button("Refresh Snapshot") { model.refresh(model.scenario) }.keyboardShortcut("u")
        }
        CommandMenu("Simulation") {
            ForEach(Grove.sizes.indices, id: \.self) { index in
                Button("Roster · \(Grove.sizes[index])") { desk.choose(index) }
                    .keyboardShortcut(
                        KeyEquivalent(Character(String(index + 1))), modifiers: [.option, .command])
            }
            Divider()
            ForEach(Scenario.allCases, id: \.self) { value in
                Button(value.rawValue) { model.refresh(value) }
            }
            if let pending = model.pending {
                Button("Check Original Receipt") { model.reconcile(pending) }.disabled(
                    model.scenario != .normal)
            }
        }
    }
}

struct Workspace: View {
    @ObservedObject var desk: Desk
    @ObservedObject var model: Rehearsal
    @Environment(\.colorScheme) private var scheme
    @Environment(\.colorSchemeContrast) private var contrast
    private var colors: Palette { Palette(dark: scheme == .dark, contrast: contrast == .increased) }
    private var review: Binding<Rehearsal.Review?> {
        Binding(get: { model.review }, set: { if $0 == nil { model.cancel() } })
    }
    var body: some View {
        GeometryReader { proxy in
            let layout = Placement(width: proxy.size.width, mode: desk.mode)
            VStack(spacing: 0) {
                toolbar
                Divider()
                if desk.mode == .wheel && !model.unavailable {
                    DetentWheel(model: model, slots: layout.wheelSlots, colors: colors)
                    Divider()
                }
                HStack(spacing: 0) {
                    if layout.sidebar {
                        PickerList(model: model, colors: colors).frame(width: 204)
                        Divider()
                    }
                    VStack(spacing: 0) {
                        if let target = model.attention {
                            Button {
                                model.select(target.root)
                            } label: {
                                HStack(spacing: 7) {
                                    Image(systemName: "exclamationmark.diamond.fill")
                                    Text(target.shortcut).bold()
                                    Text(target.decision ?? "")
                                    Spacer(minLength: 1)
                                    Image(systemName: "chevron.right")
                                }.font(.callout).foregroundStyle(colors.fruit)
                                    .padding(.horizontal, 15).padding(.vertical, 9)
                                    .background(colors.blush).contentShape(Rectangle())
                            }.buttonStyle(.plain).help("Inspect team awaiting a decision")
                        }
                        if model.scenario != .normal || model.pending != nil { recovery }
                        ScrollView {
                            if model.unavailable {
                                ContentUnavailableView(
                                    "Selection unavailable", systemImage: "leaf",
                                    description: Text(
                                        model.visible.isEmpty
                                            ? "Last selection \(model.selected.id). Reconnect to restore the roster."
                                            : "Last selection \(model.selected.id). Reconnect or inspect a different team."
                                    ))
                            } else {
                                VStack(alignment: .leading, spacing: 9) {
                                    heading
                                    HStack(alignment: .top, spacing: layout.compact ? 12 : 22) {
                                        Branches(model: model, colors: colors, small: layout.compact)
                                            .frame(maxWidth: .infinity)
                                        Inspector(model: model, colors: colors, small: layout.compact)
                                            .frame(maxWidth: .infinity)
                                    }
                                }.padding(layout.compact ? 12 : 18)
                            }
                        }
                        Divider()
                        Terminals(model: model, colors: colors)
                    }
                }
                Divider()
                HStack {
                    Label("Simulation", systemImage: "flask").fontWeight(.semibold)
                    if !model.message.isEmpty { Text(model.message).lineLimit(2) }
                    Spacer(minLength: 0)
                    Text("\(model.visible.count) teams · Snapshot \(model.revision)").monospacedDigit()
                }.font(.caption).foregroundStyle(colors.note).padding(.horizontal, 14).padding(.vertical, 6)
            }.background(colors.paper)
        }.sheet(item: review) { request in ReviewSheet(model: model, request: request) }
    }

    private var toolbar: some View {
        HStack(spacing: 6) {
            GlyphButton("chevron.left", "Back") { model.history(previous: true) }.disabled(!model.canGoBack)
            GlyphButton("chevron.right", "Forward") { model.history(previous: false) }.disabled(
                !model.canGoForward)
            Button {
                desk.finder = true
            } label: {
                Label("Find", systemImage: "magnifyingglass")
            }
            .popover(isPresented: $desk.finder) { FinderPanel(model: model) }
            .help("Find team or shortcut (⌘F)")
            Menu {
                ForEach(model.sorted) { team in
                    Button(team.shortcut) { model.select(team.root) }
                }
            } label: {
                Label("Teams", systemImage: "list.bullet")
            }
            .fixedSize().disabled(model.visible.isEmpty)
            Spacer(minLength: 0)
            Picker("Roster", selection: Binding(get: { desk.index }, set: { desk.choose($0) })) {
                ForEach(Grove.sizes.indices, id: \.self) { index in
                    Text(String(Grove.sizes[index])).tag(index)
                }
            }.pickerStyle(.segmented).labelsHidden().frame(width: 115).help("Number of demo teams")
            Menu {
                ForEach(Scenario.allCases, id: \.self) { value in
                    Button(value.rawValue) { model.refresh(value) }
                }
            } label: {
                Label("Scenario", systemImage: "slider.horizontal.3")
            }
            .fixedSize()
            GlyphButton("arrow.clockwise", "Refresh snapshot") { model.refresh(model.scenario) }
        }.padding(.horizontal, 10).padding(.vertical, 7).background(colors.card)
    }

    private var heading: some View {
        HStack {
            let team = model.current
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Text(team.title).font(.system(size: 26, weight: .semibold, design: .serif))
                        .accessibilityAddTraits(.isHeader)
                    GlyphButton(
                        model.pins.contains(team.id) ? "pin.fill" : "pin", "Toggle pin for \(team.shortcut)"
                    ) {
                        model.pin(team.id)
                    }.foregroundStyle(colors.leaf)
                }
                Text("\(team.shortcut)  /  \(team.id)").font(.caption.monospaced()).foregroundStyle(
                    colors.note)
            }
            Spacer(minLength: 5)
            let running = team.members.filter { model.terminal($0) != nil }.count
            Label("\(running) running", systemImage: "play.circle.fill").foregroundStyle(colors.leaf).font(
                .callout.bold())
        }
    }

    private var recovery: some View {
        VStack(alignment: .leading, spacing: 5) {
            if model.scenario != .normal {
                HStack {
                    Text(model.recoveryText).fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    Button("Reconnect") { model.refresh(.normal) }
                }
            }
            if let pending = model.pending {
                HStack {
                    Text("Unknown resume · \(pending.target.id) · \(pending.id.uuidString.prefix(8))")
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    Button("Check receipt") { model.reconcile(pending) }.disabled(model.scenario != .normal)
                }
            }
        }.font(.callout).padding(10).background(colors.blush)
    }
}
