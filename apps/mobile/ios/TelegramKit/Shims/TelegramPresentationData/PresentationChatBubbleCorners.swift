// PresentationData.swift: the bubble corners, which the copied resource keys
// name. The rest of PresentationData reaches the backend.
import Foundation
import UIKit

public struct PresentationChatBubbleCorners: Equatable, Hashable {
    public var mainRadius: CGFloat
    public var auxiliaryRadius: CGFloat
    public var mergeBubbleCorners: Bool
    public var hasTails: Bool
    // Mirrors PresentationChatBubbleSettings.bubbleMode. Only the app's presentation data carries false: every other
    // constructor keeps the default, so surfaces outside the chat keep their bubbles.
    public var bubbleMode: Bool
    // Mirrors PresentationChatBubbleSettings.serifMessageFont: message text is set in New York.
    public var serifMessageText: Bool
    
    public init(mainRadius: CGFloat, auxiliaryRadius: CGFloat, mergeBubbleCorners: Bool, hasTails: Bool = true, bubbleMode: Bool = true, serifMessageText: Bool = false) {
        self.mainRadius = mainRadius
        self.auxiliaryRadius = auxiliaryRadius
        self.mergeBubbleCorners = mergeBubbleCorners
        self.hasTails = hasTails
        self.bubbleMode = bubbleMode
        self.serifMessageText = serifMessageText
    }
}
