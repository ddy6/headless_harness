import SwiftUI

// Semantic shapes and labels carry the same information as the palette.
struct Palette {
    let dark: Bool
    let contrast: Bool
    private func pair(_ day: UInt32, _ night: UInt32) -> Color {
        let v = dark ? night : day
        return Color(
            red: Double(v >> 16) / 255, green: Double(v >> 8 & 255) / 255, blue: Double(v & 255) / 255)
    }
    var paper: Color { pair(0xf7f6ef, 0x191d1b) }
    var card: Color { pair(0xfffefa, 0x272c28) }
    var shade: Color { pair(0xeceee6, 0x202521) }
    var leaf: Color { pair(0x19543b, 0xa3deac) }
    var fruit: Color { pair(0x963b1f, 0xffb59c) }
    var blush: Color { pair(0xffecdc, 0x46291e) }
    var mint: Color { pair(0xdbeedc, 0x244333) }
    var note: Color { contrast ? .primary : pair(0x555e56, 0xc5c9c0) }
    var edge: Color { contrast ? .primary : pair(0xd1d6ca, 0x505b53) }
}

extension View {
    func tile(_ fill: Color, _ stroke: Color, selected: Bool = false, radius: CGFloat = 12) -> some View {
        let shape = RoundedRectangle(cornerRadius: radius, style: .continuous)
        return background(shape.fill(fill)).overlay(
            shape.strokeBorder(stroke, lineWidth: selected ? 2 : 1).allowsHitTesting(false))
    }
}

struct GlyphButton: View {
    let symbol: String
    let title: String
    let action: () -> Void
    init(_ symbol: String, _ title: String, action: @escaping () -> Void) {
        self.symbol = symbol
        self.title = title
        self.action = action
    }
    var body: some View {
        Button(action: action) {
            Image(systemName: symbol).frame(width: 25, height: 25).contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityLabel(title).help(title)
    }
}

struct SmallTitle: View {
    let text: String
    init(_ text: String) { self.text = text }
    var body: some View {
        Text(text.uppercased()).font(.system(size: 10, weight: .bold)).tracking(1.3)
            .accessibilityAddTraits(.isHeader)
    }
}

struct PickerList: View {
    @ObservedObject var model: Rehearsal
    let colors: Palette
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Image(systemName: "leaf.fill").foregroundStyle(colors.leaf)
                Text("Teams").font(.title2.bold())
                Spacer()
                Text("\(model.visible.count)").monospacedDigit().foregroundStyle(colors.note)
            }.padding(.horizontal, 8)
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 4) {
                        ForEach(model.sorted) { group in
                            if group.id == model.sorted.first?.id && model.pins.contains(group.id) {
                                SmallTitle("Pinned").padding(6)
                            }
                            if group.id == model.sorted.first(where: { !model.pins.contains($0.id) })?.id {
                                SmallTitle(model.pins.isEmpty ? "All teams" : "More teams").padding(6)
                            }
                            let selected = group.id == model.selected.team
                            HStack(spacing: 2) {
                                Button {
                                    model.select(group.root)
                                } label: {
                                    HStack(spacing: 8) {
                                        Image(
                                            systemName: group.decision == nil
                                                ? "circle.fill" : "exclamationmark.diamond.fill"
                                        )
                                        .font(.system(size: group.decision == nil ? 8 : 13))
                                        .frame(width: 15).foregroundStyle(
                                            group.decision == nil ? colors.leaf : colors.fruit)
                                        VStack(alignment: .leading, spacing: 2) {
                                            Text(group.label).fontWeight(.semibold)
                                            Text(group.shortcut).font(.caption.monospaced()).foregroundStyle(
                                                colors.note)
                                        }
                                        Spacer(minLength: 0)
                                    }.padding(.vertical, 8).padding(.leading, 10).contentShape(Rectangle())
                                }.buttonStyle(.plain)
                                    .accessibilityLabel(
                                        "\(group.shortcut), running\(group.decision == nil ? "" : ", needs decision")"
                                    )
                                    .accessibilityAddTraits(selected ? .isSelected : [])
                                let pinned = model.pins.contains(group.id)
                                GlyphButton(
                                    pinned ? "pin.fill" : "pin", "\(pinned ? "Unpin":"Pin") \(group.shortcut)"
                                ) { model.pin(group.id) }
                                .foregroundStyle(pinned ? colors.leaf : colors.note)
                            }.padding(.trailing, 5)
                                .tile(
                                    selected ? colors.mint : .clear, selected ? colors.leaf : .clear,
                                    selected: selected, radius: 9
                                )
                                .id(group.id)
                                .contextMenu {
                                    Button("Select \(group.shortcut)") { model.select(group.root) }
                                    Button(model.pins.contains(group.id) ? "Unpin" : "Pin") {
                                        model.pin(group.id)
                                    }
                                }
                        }
                    }.padding(3)
                }
                .onChange(of: model.selected.team, initial: true) { _, id in proxy.scrollTo(id) }
            }
        }.padding(.horizontal, 9).padding(.top, 17).background(colors.shade)
    }
}

struct DetentWheel: View {
    @ObservedObject var model: Rehearsal
    let slots: Int
    let colors: Palette
    @Environment(\.accessibilityReduceMotion) private var reduced
    @GestureState private var travel: CGFloat = 0
    private func turn(_ amount: Int) {
        let previous = model.selected.team
        withAnimation(reduced ? nil : .snappy(duration: 0.19)) { model.step(amount) }
        if model.selected.team != previous {
            NSHapticFeedbackManager.defaultPerformer.perform(.alignment, performanceTime: .now)
        }
    }
    var body: some View {
        HStack(spacing: 6) {
            GlyphButton("chevron.left", "Previous team") { turn(-1) }.disabled(model.neighbor(-1) == nil)
            HStack(spacing: 6) {
                ForEach(model.wheel(slots: slots)) { group in
                    let selected = group.id == model.current.id
                    Button {
                        if !selected, let dest = model.visible.firstIndex(of: group),
                            let origin = model.visible.firstIndex(of: model.current)
                        {
                            turn(dest - origin)
                        } else {
                            model.select(group.root)
                        }
                    } label: {
                        VStack(spacing: 4) {
                            HStack(spacing: 5) {
                                Image(
                                    systemName: group.decision != nil
                                        ? "exclamationmark.diamond.fill"
                                        : selected ? "leaf.fill" : "circle.fill"
                                )
                                .font(.system(size: selected || group.decision != nil ? 12 : 7))
                                .foregroundStyle(group.decision != nil ? colors.fruit : colors.leaf)
                                Text(group.title).font(.system(size: selected ? 15 : 13, weight: .semibold))
                            }
                            Text(group.shortcut).font(.caption.monospaced()).foregroundStyle(colors.note)
                        }
                        .frame(maxWidth: 165, minHeight: selected ? 57 : 46)
                        .tile(
                            selected ? colors.mint : colors.card, selected ? colors.leaf : colors.edge,
                            selected: selected
                        )
                        .contentShape(Rectangle())
                    }.buttonStyle(.plain)
                        .accessibilityLabel(
                            "\(group.shortcut), running\(group.decision == nil ? "" : ", needs decision")"
                        )
                        .accessibilityAddTraits(selected ? .isSelected : [])
                }
            }
            .frame(maxWidth: .infinity, minHeight: 60)
            .offset(x: reduced ? 0 : travel)
            .clipped()
            .contentShape(Rectangle())
            .simultaneousGesture(
                DragGesture(minimumDistance: 12)
                    .updating($travel) { value, state, _ in
                        state = max(-24, min(24, value.translation.width / 3))
                    }
                    .onEnded { value in
                        let d = value.translation
                        if abs(d.width) > 26 && abs(d.width) > abs(d.height) { turn(d.width < 0 ? 1 : -1) }
                    }
            )
            .accessibilityElement(children: .contain)
            .accessibilityLabel("Team wheel")
            .accessibilityValue(model.current.shortcut)
            .accessibilityAdjustableAction { direction in turn(direction == .increment ? 1 : -1) }
            GlyphButton("chevron.right", "Next team") { turn(1) }.disabled(model.neighbor(1) == nil)
        }.padding(.horizontal, 12).padding(.vertical, 6).background(colors.shade)
    }
}

struct FinderPanel: View {
    @ObservedObject var model: Rehearsal
    @State private var query = ""
    @FocusState private var typing: Bool
    @Environment(\.dismiss) private var dismiss
    private var matches: [Grove.Group] {
        model.grove.matching(query).filter { model.visible.contains($0) }
    }
    private func go(_ group: Grove.Group) {
        model.select(group.root)
        dismiss()
    }
    var body: some View {
        VStack(spacing: 10) {
            TextField("Find team, shortcut or deployment", text: $query)
                .focused($typing).textFieldStyle(.roundedBorder)
                .onSubmit {
                    if let exact = matches.first(where: { $0.shortcut == query.lowercased() }) {
                        go(exact)
                    } else if matches.count == 1 {
                        go(matches[0])
                    }
                }
            if matches.isEmpty { Text("No matching teams").padding() }
            ScrollView {
                VStack {
                    ForEach(matches) { group in
                        Button {
                            go(group)
                        } label: {
                            HStack {
                                Text(group.label).bold()
                                Text(group.shortcut).font(.callout.monospaced())
                                Spacer()
                                Text(group.id).font(.caption.monospaced())
                            }.padding(6).contentShape(Rectangle())
                        }.buttonStyle(.plain)
                    }
                }
            }
            Button("Close") { dismiss() }.keyboardShortcut(.cancelAction)
        }.padding().frame(width: 340, height: 310).onAppear { typing = true }
    }
}

struct Terminals: View {
    @ObservedObject var model: Rehearsal
    let colors: Palette
    @Environment(\.accessibilityReduceMotion) private var reduced
    var body: some View {
        let entries = model.recent.filter { leaf in model.visible.contains { $0.id == leaf.team } }
        ScrollViewReader { proxy in
            VStack(alignment: .leading, spacing: 5) {
                HStack {
                    SmallTitle("Recent terminals")
                    Text("· \(entries.count)").font(.caption.monospacedDigit())
                    Spacer()
                    GlyphButton("backward.end", "First terminal") {
                        if let first = entries.first { proxy.scrollTo(first.id, anchor: .leading) }
                    }
                    GlyphButton("forward.end", "Last terminal") {
                        if let last = entries.last { proxy.scrollTo(last.id, anchor: .trailing) }
                    }
                }
                ScrollView(.horizontal) {
                    LazyHStack(spacing: 8) {
                        ForEach(entries) { leaf in
                            let active = model.selected == leaf
                            Button {
                                model.select(leaf)
                            } label: {
                                HStack(spacing: 8) {
                                    Image(systemName: "terminal").foregroundStyle(colors.leaf)
                                    VStack(alignment: .leading, spacing: 1) {
                                        Text(model.grove.team(leaf.team)?.shortcut ?? "").font(
                                            .callout.bold())
                                        Text(leaf.caption).font(.caption.monospaced()).foregroundStyle(
                                            colors.note)
                                    }
                                    if active {
                                        Image(systemName: "checkmark.circle.fill").foregroundStyle(
                                            colors.leaf)
                                    }
                                }.padding(.horizontal, 10).frame(
                                    minWidth: 145, minHeight: 45, alignment: .leading
                                )
                                .tile(
                                    active ? colors.mint : colors.card, active ? colors.leaf : colors.edge,
                                    selected: active, radius: 9
                                )
                                .contentShape(Rectangle())
                            }.buttonStyle(.plain).id(leaf.id)
                                .accessibilityLabel(
                                    "Inspect \(leaf.caption), \(leaf.team), \(model.terminal(leaf) ?? "")"
                                )
                                .accessibilityAddTraits(active ? .isSelected : [])
                        }
                    }.scrollTargetLayout()
                }.frame(height: 51).scrollTargetBehavior(.viewAligned)
                    .onChange(of: model.selected, initial: true) { _, leaf in
                        withAnimation(reduced ? nil : .easeOut(duration: 0.15)) {
                            proxy.scrollTo(model.terminal(leaf) == nil ? model.current.root.id : leaf.id)
                        }
                    }
                    .onChange(of: model.recent) { _, items in
                        if let id = items.first?.id { proxy.scrollTo(id, anchor: .leading) }
                    }
            }
        }.padding(.horizontal, 16).padding(.vertical, 6).background(colors.shade)
    }
}
