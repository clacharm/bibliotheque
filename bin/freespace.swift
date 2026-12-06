import Foundation
// Prints the space macOS can make available for important usage (free + purgeable), in GB, as the Finder shows it.
let v = try URL(fileURLWithPath: "/").resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey])
print(Int(Double(v.volumeAvailableCapacityForImportantUsage ?? 0) / 1e9))
