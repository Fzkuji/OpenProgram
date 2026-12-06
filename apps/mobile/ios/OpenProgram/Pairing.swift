import AVFoundation
import SwiftUI
import UIKit
import VisionKit

// Pairing a computer: what Telegram has no screen for. The phone has no
// sign-in; it is paired with a computer by the code the computer shows.

/// First screen: one action, scan the code the computer shows.
struct PairView: View {
    @EnvironmentObject private var store: ComputerStore
    @Environment(\.dismiss) private var dismiss
    var inSheet = false
    @State private var scanning = false
    @State private var cameraDenied = false
    @State private var busy = false
    @State private var problem: String?

    var body: some View {
        VStack(spacing: 0) {
            Spacer()
            Image("Logo")
                .resizable()
                .frame(width: 96, height: 96)
                .clipShape(RoundedRectangle(cornerRadius: 24, style: .continuous))
                .shadow(color: Color.black.opacity(0.14), radius: 14, y: 8)
            Text("Connect your computer")
                .font(.system(size: 28, weight: .bold))
                .padding(.top, 26)
            Text("In OpenProgram on the computer, open **Settings → Devices → Add device** and scan the code it shows.")
                .font(.system(size: 16))
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .padding(.top, 10)
                .padding(.horizontal, 32)
            if let problem {
                Text(problem)
                    .font(.footnote)
                    .foregroundStyle(.red)
                    .multilineTextAlignment(.center)
                    .padding(.top, 16)
                    .padding(.horizontal, 28)
            }
            if cameraDenied {
                VStack(spacing: 8) {
                    Text(isChinese
                         ? "需要在系统设置中开启相机权限，才能扫描电脑配对码。"
                         : "Camera access is off. Allow OpenProgram to use the camera in Settings to scan the pairing code.")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                    Button(isChinese ? "前往设置" : "Open Settings") {
                        if let url = URL(string: UIApplication.openSettingsURLString) {
                            UIApplication.shared.open(url)
                        }
                    }
                    .font(.footnote.weight(.semibold))
                }
                .padding(.top, 14)
                .padding(.horizontal, 28)
            }
            Spacer()
            VStack(spacing: 12) {
                Button {
                    requestAndStartScan()
                } label: {
                    Label("Scan QR code", systemImage: "qrcode.viewfinder")
                        .font(.system(size: 17, weight: .semibold))
                        .frame(maxWidth: .infinity)
                        .frame(height: 50)
                }
                .foregroundStyle(.white)
                .background(Color(red: 0.0, green: 0.478, blue: 1.0), in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                .disabled(busy || !DataScannerViewController.isSupported)
                // The system's paste button: tapping it is the consent, so
                // iOS shows no "Allow Paste" prompt.
                PasteButton(payloadType: String.self) { strings in
                    guard let text = strings.first else { return }
                    Task { await pair(text) }
                }
                .labelStyle(.titleAndIcon)
                .buttonBorderShape(.roundedRectangle(radius: 14))
                .controlSize(.large)
                .disabled(busy)
                Button {
                    store.enterDemoMode()
                } label: {
                    Text("Explore Demo")
                        .font(.system(size: 15, weight: .medium))
                        .foregroundStyle(Color(red: 0.0, green: 0.478, blue: 1.0))
                        .padding(.vertical, 8)
                }
                .disabled(busy)
            }
            .padding(.horizontal, 24)
            .padding(.bottom, 20)
        }
        .background(Color(uiColor: .systemBackground))
        .overlay { if busy { ProgressView().controlSize(.large) } }
        .fullScreenCover(isPresented: $scanning) {
            ScannerView { text in
                scanning = false
                Task { await pair(text) }
            } onCancel: {
                scanning = false
            }
            .ignoresSafeArea()
        }
    }

    private var isChinese: Bool {
        Locale.preferredLanguages.first?.hasPrefix("zh") == true
    }

    private func requestAndStartScan() {
        cameraDenied = false
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            scanning = true
        case .notDetermined:
            Task {
                let granted = await AVCaptureDevice.requestAccess(for: .video)
                await MainActor.run {
                    if granted {
                        cameraDenied = false
                        scanning = true
                    } else {
                        cameraDenied = true
                    }
                }
            }
        case .denied, .restricted:
            cameraDenied = true
        @unknown default:
            cameraDenied = true
        }
    }

    private func pair(_ link: String) async {
        busy = true
        problem = nil
        do {
            try await store.pair(link: link)
            if inSheet { dismiss() }
        } catch {
            problem = error.localizedDescription
        }
        busy = false
    }
}

/// The camera, reading the first QR code it sees.
struct ScannerView: UIViewControllerRepresentable {
    let onCode: (String) -> Void
    let onCancel: () -> Void

    func makeCoordinator() -> Coordinator { Coordinator(onCode: onCode) }

    func makeUIViewController(context: Context) -> UINavigationController {
        let scanner = DataScannerViewController(
            recognizedDataTypes: [.barcode(symbologies: [.qr])],
            qualityLevel: .balanced,
            isHighlightingEnabled: true
        )
        scanner.delegate = context.coordinator
        scanner.navigationItem.leftBarButtonItem = UIBarButtonItem(
            systemItem: .cancel, primaryAction: UIAction { _ in onCancel() }
        )
        let coordinator = context.coordinator
        return ScannerNavigationController(scanner: scanner, shouldScan: { [weak coordinator] in
            coordinator?.done == false
        })
    }

    func updateUIViewController(_ controller: UINavigationController, context: Context) {
        if let nav = controller as? ScannerNavigationController, nav.viewIfLoaded?.window != nil {
            nav.startIfNeeded()
        }
    }

    private final class ScannerNavigationController: UINavigationController {
        private let scanner: DataScannerViewController
        private let shouldScan: () -> Bool

        init(scanner: DataScannerViewController, shouldScan: @escaping () -> Bool) {
            self.scanner = scanner
            self.shouldScan = shouldScan
            super.init(rootViewController: scanner)
        }

        @available(*, unavailable)
        required init?(coder aDecoder: NSCoder) {
            fatalError("init(coder:) has not been implemented")
        }

        override func viewDidAppear(_ animated: Bool) {
            super.viewDidAppear(animated)
            startIfNeeded()
        }

        override func viewWillDisappear(_ animated: Bool) {
            super.viewWillDisappear(animated)
            if scanner.isScanning {
                scanner.stopScanning()
            }
        }

        func startIfNeeded() {
            guard shouldScan(),
                  !scanner.isScanning,
                  DataScannerViewController.isSupported,
                  DataScannerViewController.isAvailable else { return }
            try? scanner.startScanning()
        }
    }

    final class Coordinator: NSObject, DataScannerViewControllerDelegate {
        let onCode: (String) -> Void
        private(set) var done = false

        init(onCode: @escaping (String) -> Void) { self.onCode = onCode }

        func dataScanner(_ scanner: DataScannerViewController, didAdd items: [RecognizedItem], allItems: [RecognizedItem]) {
            handle(items, in: scanner)
        }

        func dataScanner(_ scanner: DataScannerViewController, didUpdate items: [RecognizedItem], allItems: [RecognizedItem]) {
            handle(items, in: scanner)
        }

        private func handle(_ items: [RecognizedItem], in scanner: DataScannerViewController) {
            guard !done else { return }
            for case .barcode(let code) in items {
                if let text = code.payloadStringValue {
                    done = true
                    scanner.stopScanning()
                    onCode(text)
                    return
                }
            }
        }
    }
}

/// The paired computers: which one is in use, add another, forget one.
struct ComputersView: View {
    @EnvironmentObject private var store: ComputerStore
    @Environment(\.dismiss) private var dismiss
    @State private var adding = false

    var body: some View {
        NavigationStack {
            List {
                Section("Computers") {
                    ForEach(store.computers) { computer in
                        Button {
                            store.select(computer.id)
                            dismiss()
                        } label: {
                            HStack(spacing: 12) {
                                Image("Logo").resizable().frame(width: 30, height: 30)
                                    .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(computer.displayName).foregroundStyle(.primary)
                                    Text(status(of: computer)).font(.footnote).foregroundStyle(.secondary)
                                }
                                Spacer()
                                if computer.id == store.currentID {
                                    Image(systemName: "checkmark").foregroundStyle(.tint)
                                }
                            }
                        }
                    }
                    .onDelete { offsets in
                        offsets.map { store.computers[$0].id }.forEach(store.forget)
                    }
                    Button {
                        adding = true
                    } label: {
                        Label("Add computer", systemImage: "plus")
                    }
                }
            }
            .navigationTitle("Computers")
            .toolbar {
                ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } }
            }
            .sheet(isPresented: $adding) { PairView(inSheet: true) }
        }
    }

    private func status(of computer: Computer) -> String {
        guard computer.id == store.currentID, let address = store.address else {
            return String(localized: "Not connected")
        }
        let via = ComputerStore.isLocal(address) ? String(localized: "Same Wi-Fi") : String(localized: "Anywhere")
        return String(localized: "Connected · \(via)")
    }
}
