import AccountContext
import BrowserUI
import Display
import Foundation
import Postbox
import TelegramCore
import TelegramUI

/// Files of a computer as Telegram's documents.
enum ComputerFiles {
    /// Shows a file as Telegram shows a document: in its browser when that
    /// takes the kind, else in the system's viewer.
    static func open(_ name: String, _ data: Data, context: AccountContext, push: (ViewController) -> Void) {
        let kind = (name as NSString).pathExtension.lowercased()
        let isText = !BrowserScreen.supportedDocumentExtensions.contains(kind) && String(data: data, encoding: .utf8) != nil
        // Of any kind, the browser reads a text as such by its type.
        let file = self.document(name, size: Int64(data.count), mimeType: isText ? "text/plain" : "application/octet-stream")
        context.account.postbox.mediaBox.storeResourceData(file.resource.id, data: data, synchronous: true)
        let reference = FileMediaReference.standalone(media: file)
        switch kind {
        case "md":
            push(BrowserScreen(context: context, subject: .markdownDocument(file: reference, canShare: true)))
        case "pdf":
            push(BrowserScreen(context: context, subject: .pdfDocument(file: reference, canShare: true)))
        case _ where isText || BrowserScreen.supportedDocumentExtensions.contains(kind):
            push(BrowserScreen(context: context, subject: .document(file: reference, canShare: true)))
        default:
            presentComputerDocument(context: context, file: file)
        }
    }

    /// Shows a diff as a page with one block of code, which Telegram colours.
    static func open(diff: String, of name: String, context: AccountContext, push: (ViewController) -> Void) {
        var fence = "```"
        while diff.contains(fence) {
            fence += "`"
        }
        self.open(name + ".diff.md", Data("\(fence)diff\n\(diff)\n\(fence)\n".utf8), context: context, push: push)
    }

    static func document(_ name: String, size: Int64?, mimeType: String = "application/octet-stream") -> TelegramMediaFile {
        let id = Int64.random(in: 1 ... Int64.max)
        return TelegramMediaFile(fileId: EngineMedia.Id(namespace: Namespaces.Media.LocalFile, id: id), partialReference: nil, resource: LocalFileMediaResource(fileId: id, size: size), previewRepresentations: [], videoThumbnails: [], immediateThumbnailData: nil, mimeType: mimeType, size: size, attributes: [.FileName(fileName: name)], alternativeRepresentations: [])
    }
}
