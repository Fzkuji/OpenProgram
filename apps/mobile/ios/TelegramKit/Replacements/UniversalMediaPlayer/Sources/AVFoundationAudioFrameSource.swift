// AVFoundation-backed audio MediaFrameSource so audio-only playback (voice messages,
// audio attachments, music) works without the FFMpegBinding stub.
import Foundation
import AVFoundation
import CoreMedia
import SwiftSignalKit
import Postbox
import TelegramCore

private final class AVFoundationPassthroughAudioDecoder: MediaTrackFrameDecoder {
    private var queuedFrames: [MediaTrackFrame] = []
    private var resetDecoderOnNextFrame = true

    func send(frame: MediaTrackDecodableFrame) -> Bool {
        guard let sampleBuffer = frame.decodedSampleBuffer else {
            return false
        }
        let resetDecoder = self.resetDecoderOnNextFrame
        self.resetDecoderOnNextFrame = false
        self.queuedFrames.append(MediaTrackFrame(type: .audio, sampleBuffer: sampleBuffer, resetDecoder: resetDecoder, decoded: true))
        return true
    }

    func decode() -> MediaTrackFrame? {
        if self.queuedFrames.isEmpty {
            return nil
        }
        return self.queuedFrames.removeFirst()
    }

    func takeQueuedFrame() -> MediaTrackFrame? {
        if self.queuedFrames.isEmpty {
            return nil
        }
        return self.queuedFrames.removeFirst()
    }

    func takeRemainingFrame() -> MediaTrackFrame? {
        if self.queuedFrames.isEmpty {
            return nil
        }
        return self.queuedFrames.removeFirst()
    }

    func reset() {
        self.queuedFrames.removeAll()
        self.resetDecoderOnNextFrame = true
    }

    func sendEndToDecoder() -> Bool {
        return true
    }
}

private func detectAudioExtension(atPath path: String) -> String {
    guard let handle = FileHandle(forReadingAtPath: path) else {
        return "m4a"
    }
    defer { try? handle.close() }
    let header = handle.readData(ofLength: 16)
    let bytes = [UInt8](header)
    if bytes.count >= 8 {
        if bytes[4 ..< 8].elementsEqual("ftyp".utf8) {
            return "m4a"
        }
        if bytes.starts(with: "RIFF".utf8) {
            return "wav"
        }
        if bytes.starts(with: "caff".utf8) {
            return "caf"
        }
        if bytes.starts(with: "ID3".utf8) || (bytes[0] == 0xFF && (bytes[1] & 0xE0) == 0xE0) {
            return "mp3"
        }
        if bytes.starts(with: "fLaC".utf8) {
            return "flac"
        }
        if bytes.starts(with: "OggS".utf8) {
            return "ogg"
        }
    }
    let pathExt = (path as NSString).pathExtension.lowercased()
    return pathExt.isEmpty ? "m4a" : pathExt
}

private func makePlayableURL(from path: String) -> (url: URL, cleanupURL: URL?) {
    let ext = detectAudioExtension(atPath: path)
    let existingExt = (path as NSString).pathExtension.lowercased()
    if !existingExt.isEmpty && existingExt == ext {
        return (URL(fileURLWithPath: path), nil)
    }
    let tempURL = URL(fileURLWithPath: NSTemporaryDirectory())
        .appendingPathComponent("openprogram-play-\(UUID().uuidString).\(ext)")
    let fm = FileManager.default
    try? fm.removeItem(at: tempURL)
    let sourceURL = URL(fileURLWithPath: path)
    do {
        try fm.linkItem(at: sourceURL, to: tempURL)
        return (tempURL, tempURL)
    } catch {
        do {
            try fm.copyItem(at: sourceURL, to: tempURL)
            return (tempURL, tempURL)
        } catch {
            return (sourceURL, nil)
        }
    }
}

final class AVFoundationAudioFrameSource: NSObject, MediaFrameSource {
    private let queue: Queue
    private let postbox: Postbox
    private let userLocation: MediaResourceUserLocation
    private let userContentType: MediaResourceUserContentType
    private let resourceReference: MediaResourceReference
    private let tempFilePath: String?
    private let fetchAutomatically: Bool
    private let stallDuration: Double
    private let lowWaterDuration: Double
    private let highWaterDuration: Double
    private let storeAfterDownload: (() -> Void)?

    private let workerQueue = DispatchQueue(label: "ai.openprogram.avfoundation.audiosource")
    private let eventSinkBag = Bag<(MediaTrackEvent) -> Void>()

    private var assetReader: AVAssetReader?
    private var trackOutput: AVAssetReaderTrackOutput?
    private var cleanupURL: URL?
    private var requestedFrameGenerationTimestamp: Double?
    private var generatingFrames = false
    private var reachedEOF = false

    private let resourceDisposable = MetaDisposable()
    private let fetchDisposable = MetaDisposable()

    init(
        queue: Queue,
        postbox: Postbox,
        userLocation: MediaResourceUserLocation,
        userContentType: MediaResourceUserContentType,
        resourceReference: MediaResourceReference,
        tempFilePath: String?,
        fetchAutomatically: Bool,
        stallDuration: Double,
        lowWaterDuration: Double,
        highWaterDuration: Double,
        storeAfterDownload: (() -> Void)?
    ) {
        self.queue = queue
        self.postbox = postbox
        self.userLocation = userLocation
        self.userContentType = userContentType
        self.resourceReference = resourceReference
        self.tempFilePath = tempFilePath
        self.fetchAutomatically = fetchAutomatically
        self.stallDuration = stallDuration
        self.lowWaterDuration = lowWaterDuration
        self.highWaterDuration = highWaterDuration
        self.storeAfterDownload = storeAfterDownload
        super.init()
    }

    deinit {
        self.resourceDisposable.dispose()
        self.fetchDisposable.dispose()
        self.assetReader?.cancelReading()
        if let cleanupURL = self.cleanupURL {
            try? FileManager.default.removeItem(at: cleanupURL)
        }
    }

    func addEventSink(_ f: @escaping (MediaTrackEvent) -> Void) -> Int {
        assert(self.queue.isCurrent())
        return self.eventSinkBag.add(f)
    }

    func removeEventSink(_ index: Int) {
        assert(self.queue.isCurrent())
        self.eventSinkBag.remove(index)
    }

    func generateFrames(until timestamp: Double, types: [MediaTrackFrameType]) {
        assert(self.queue.isCurrent())
        guard types.contains(.audio), !self.reachedEOF else {
            return
        }
        if let prev = self.requestedFrameGenerationTimestamp, prev >= timestamp {
            return
        }
        self.requestedFrameGenerationTimestamp = timestamp
        self.internalGenerateFrames(until: timestamp)
    }

    private func internalGenerateFrames(until timestamp: Double) {
        if self.generatingFrames || self.reachedEOF {
            return
        }
        guard let reader = self.assetReader, let output = self.trackOutput else {
            return
        }
        self.generatingFrames = true
        let queue = self.queue
        self.workerQueue.async { [weak self] in
            var frames: [MediaTrackDecodableFrame] = []
            var eof = false
            while reader.status == .reading {
                guard let sampleBuffer = output.copyNextSampleBuffer() else {
                    eof = true
                    break
                }
                let rawPts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
                let pts = rawPts.isValid ? rawPts : .zero
                let rawDur = CMSampleBufferGetDuration(sampleBuffer)
                let numSamples = CMSampleBufferGetNumSamples(sampleBuffer)
                let dur: CMTime
                if rawDur.isValid && CMTimeGetSeconds(rawDur) > 0 {
                    dur = rawDur
                } else {
                    dur = CMTime(value: Int64(max(1, numSamples)), timescale: 44100)
                }
                frames.append(MediaTrackDecodableFrame(type: .audio, sampleBuffer: sampleBuffer, pts: pts, duration: dur))
                if CMTimeGetSeconds(CMTimeAdd(pts, dur)) >= timestamp {
                    break
                }
            }
            if !eof && reader.status != .reading {
                eof = true
            }
            queue.async { [weak self] in
                guard let self else {
                    return
                }
                self.generatingFrames = false
                if eof {
                    self.reachedEOF = true
                }
                for sink in self.eventSinkBag.copyItems() {
                    if !frames.isEmpty {
                        sink(.frames(frames))
                    }
                    if eof {
                        sink(.endOfStream)
                    }
                }
                if !eof, let nextTarget = self.requestedFrameGenerationTimestamp, nextTarget > timestamp {
                    self.internalGenerateFrames(until: nextTarget)
                }
            }
        }
    }

    func seek(timestamp: Double) -> Signal<QueueLocalObject<MediaFrameSourceSeekResult>, MediaFrameSourceSeekError> {
        assert(self.queue.isCurrent())

        return Signal { [weak self] subscriber in
            guard let self else {
                subscriber.putError(.generic)
                return EmptyDisposable
            }

            let resolvePath: Signal<String?, NoError>
            if let tempFilePath = self.tempFilePath, FileManager.default.fileExists(atPath: tempFilePath) {
                resolvePath = .single(tempFilePath)
            } else {
                if self.fetchAutomatically {
                    self.fetchDisposable.set(fetchedMediaResource(
                        mediaBox: self.postbox.mediaBox,
                        userLocation: self.userLocation,
                        userContentType: self.userContentType,
                        reference: self.resourceReference
                    ).start())
                }
                resolvePath = self.postbox.mediaBox.resourceData(
                    self.resourceReference.resource,
                    pathExtension: nil,
                    option: .complete(waitUntilFetchStatus: false)
                )
                |> filter { $0.complete }
                |> take(1)
                |> map { [weak self] data -> String? in
                    if data.complete {
                        self?.storeAfterDownload?()
                        return data.path
                    }
                    return nil
                }
            }

            let queue = self.queue
            let innerDisposable = resolvePath.start(next: { [weak self] resolvedPath in
                guard let self, let path = resolvedPath else {
                    subscriber.putError(.generic)
                    return
                }
                self.workerQueue.async { [weak self] in
                    guard let self else {
                        return
                    }
                    self.assetReader?.cancelReading()
                    if let oldCleanup = self.cleanupURL {
                        try? FileManager.default.removeItem(at: oldCleanup)
                        self.cleanupURL = nil
                    }

                    let prepared = makePlayableURL(from: path)
                    self.cleanupURL = prepared.cleanupURL

                    let asset = AVURLAsset(url: prepared.url)
                    asset.loadValuesAsynchronously(forKeys: ["tracks", "duration"]) { [weak self] in
                        guard let self else {
                            return
                        }
                        self.workerQueue.async { [weak self] in
                            guard let self else {
                                return
                            }
                            let audioTracks = asset.tracks(withMediaType: .audio)
                            guard let track = audioTracks.first else {
                                queue.async {
                                    subscriber.putError(.generic)
                                }
                                return
                            }
                            let durationTime = asset.duration
                            let durationSeconds = CMTimeGetSeconds(durationTime)
                            let safeDuration = (durationTime.isValid && durationSeconds.isFinite && durationSeconds > 0)
                                ? durationTime
                                : CMTime(seconds: 0.0, preferredTimescale: 44100)

                            let clampedSeek = max(0.0, min(timestamp, durationSeconds.isFinite && durationSeconds > 0 ? durationSeconds : timestamp))
                            let seekTime = CMTime(seconds: clampedSeek, preferredTimescale: 44100)

                            guard let reader = try? AVAssetReader(asset: asset) else {
                                queue.async {
                                    subscriber.putError(.generic)
                                }
                                return
                            }
                            reader.timeRange = CMTimeRange(start: seekTime, duration: .positiveInfinity)
                            let outputSettings: [String: Any] = [
                                AVFormatIDKey: kAudioFormatLinearPCM,
                                AVSampleRateKey: 44100,
                                AVNumberOfChannelsKey: 2,
                                AVLinearPCMBitDepthKey: 16,
                                AVLinearPCMIsFloatKey: false,
                                AVLinearPCMIsBigEndianKey: false,
                                AVLinearPCMIsNonInterleaved: false,
                            ]
                            let output = AVAssetReaderTrackOutput(track: track, outputSettings: outputSettings)
                            output.alwaysCopiesSampleData = false
                            guard reader.canAdd(output) else {
                                queue.async {
                                    subscriber.putError(.generic)
                                }
                                return
                            }
                            reader.add(output)
                            guard reader.startReading() else {
                                queue.async {
                                    subscriber.putError(.generic)
                                }
                                return
                            }

                            queue.async { [weak self] in
                                guard let self else {
                                    reader.cancelReading()
                                    return
                                }
                                self.assetReader = reader
                                self.trackOutput = output
                                self.requestedFrameGenerationTimestamp = nil
                                self.generatingFrames = false
                                self.reachedEOF = false

                                let result = QueueLocalObject(queue: queue) { [weak self] () -> MediaFrameSourceSeekResult in
                                    guard let self else {
                                        return MediaFrameSourceSeekResult(
                                            buffers: MediaPlaybackBuffers(audioBuffer: nil, videoBuffer: nil),
                                            extraDecodedVideoFrames: [],
                                            timestamp: seekTime
                                        )
                                    }
                                    let audioBuffer = MediaTrackFrameBuffer(
                                        frameSource: self,
                                        decoder: AVFoundationPassthroughAudioDecoder(),
                                        type: .audio,
                                        startTime: .zero,
                                        duration: safeDuration,
                                        rotationAngle: 0.0,
                                        aspect: 1.0,
                                        stallDuration: self.stallDuration,
                                        lowWaterDuration: self.lowWaterDuration,
                                        highWaterDuration: self.highWaterDuration
                                    )
                                    return MediaFrameSourceSeekResult(
                                        buffers: MediaPlaybackBuffers(audioBuffer: audioBuffer, videoBuffer: nil),
                                        extraDecodedVideoFrames: [],
                                        timestamp: seekTime
                                    )
                                }
                                subscriber.putNext(result)
                                subscriber.putCompletion()
                            }
                        }
                    }
                }
            })

            return ActionDisposable {
                innerDisposable.dispose()
            }
        }
        |> runOn(self.queue)
    }
}
