import Foundation
import Display
import AccountContext

// In the place of Telegram's SimPlanStatusCheck.swift. Telegram's file asks
// CoreTelephony's phone-number API (`CTCellularPlanStatus`, iOS 27), which is
// in the SDK of Xcode 27 and not in the one this app is built with. The Debug
// Settings row stays; here it does nothing.
func presentSimPlanStatusCheck(context: AccountContext, present: @escaping (ViewController) -> Void) {
}
