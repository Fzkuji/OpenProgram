import Foundation

public enum OpenProgramDeviceHooks {
    public static var activeComputerHash: (() -> Int64?)?
    public static var switchComputer: ((Int64) -> Void)?
    public static var isDemoMode: (() -> Bool)?
    public static var exitDemoMode: (() -> Void)?
    public static var isPairingLink: ((String) -> Bool)?
    public static var pairLink: ((String, @escaping (Result<String, Error>) -> Void) -> Void)?
}
