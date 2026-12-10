import SwiftUI

/// Keep each report name and value together when macOS groups adjacent static text.
struct ReportField: View {
    let name: String
    let value: String

    init(_ name: String, value: String) {
        self.name = name
        self.value = value
    }

    var body: some View {
        LabeledContent {
            Text(verbatim: value)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        } label: {
            Text(verbatim: name)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(Text(verbatim: "\(name): \(value)"))
        .accessibilityAddTraits(.isStaticText)
    }
}
