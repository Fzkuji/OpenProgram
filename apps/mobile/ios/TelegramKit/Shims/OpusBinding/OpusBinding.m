// Native AVFoundation-backed implementation of OpusBinding for iOS voice
// recording and decoding, producing M4A (AAC-LC) with WAV fallback.
#import <Foundation/Foundation.h>
#import <AVFoundation/AVFoundation.h>
#include <string.h>

#import "OpusBinding/OggOpusReader.h"
#import "OpusBinding/OpusBinding.h"
#import "OpusBinding/TGDataItem.h"
#import "OpusBinding/TGOggOpusWriter.h"

static const double kOpusSampleRate = 48000.0;

static NSString *OpusDetectAudioExtension(NSData *data, NSString *fallbackExt) {
    if (data.length >= 8) {
        const uint8_t *bytes = (const uint8_t *)data.bytes;
        if (memcmp(bytes + 4, "ftyp", 4) == 0) {
            return @"m4a";
        }
        if (memcmp(bytes, "RIFF", 4) == 0) {
            return @"wav";
        }
        if (memcmp(bytes, "caff", 4) == 0) {
            return @"caf";
        }
        if (memcmp(bytes, "ID3", 3) == 0 || (bytes[0] == 0xFF && (bytes[1] & 0xE0) == 0xE0)) {
            return @"mp3";
        }
        if (memcmp(bytes, "fLaC", 4) == 0) {
            return @"flac";
        }
    }
    return fallbackExt.length > 0 ? fallbackExt : @"m4a";
}

static NSData *OpusBuildWavData(NSData *pcmData, uint32_t sampleRate) {
    uint32_t dataSize = (uint32_t)pcmData.length;
    uint32_t riffSize = 36 + dataSize;
    uint16_t audioFormat = 1;
    uint16_t numChannels = 1;
    uint16_t bitsPerSample = 16;
    uint32_t byteRate = sampleRate * numChannels * (bitsPerSample / 8);
    uint16_t blockAlign = numChannels * (bitsPerSample / 8);
    uint32_t fmtSize = 16;

    NSMutableData *wav = [NSMutableData dataWithCapacity:44 + dataSize];
    [wav appendBytes:"RIFF" length:4];
    [wav appendBytes:&riffSize length:4];
    [wav appendBytes:"WAVE" length:4];
    [wav appendBytes:"fmt " length:4];
    [wav appendBytes:&fmtSize length:4];
    [wav appendBytes:&audioFormat length:2];
    [wav appendBytes:&numChannels length:2];
    [wav appendBytes:&sampleRate length:4];
    [wav appendBytes:&byteRate length:4];
    [wav appendBytes:&blockAlign length:2];
    [wav appendBytes:&bitsPerSample length:2];
    [wav appendBytes:"data" length:4];
    [wav appendBytes:&dataSize length:4];
    if (pcmData.length > 0) {
        [wav appendData:pcmData];
    }
    return [wav copy];
}

static NSData * _Nullable OpusEncodeM4AData(NSData *pcmData) {
    NSUInteger totalSamples = pcmData.length / sizeof(int16_t);
    if (totalSamples == 0) {
        return nil;
    }

    NSString *tempPath = [NSTemporaryDirectory() stringByAppendingPathComponent:
        [NSString stringWithFormat:@"openprogram-voice-%@.m4a", [[NSUUID UUID] UUIDString]]];
    NSURL *tempURL = [NSURL fileURLWithPath:tempPath];
    [[NSFileManager defaultManager] removeItemAtURL:tempURL error:nil];

    NSDictionary *settings = @{
        AVFormatIDKey: @(kAudioFormatMPEG4AAC),
        AVSampleRateKey: @(kOpusSampleRate),
        AVNumberOfChannelsKey: @(1),
        AVEncoderBitRateKey: @(48000),
    };

    NSError *error = nil;
    AVAudioFile *file = [[AVAudioFile alloc] initForWriting:tempURL settings:settings error:&error];
    if (!file || error) {
        [[NSFileManager defaultManager] removeItemAtURL:tempURL error:nil];
        return nil;
    }

    AVAudioFormat *processingFormat = file.processingFormat;
    const AVAudioFrameCount chunkFrames = 4096;
    AVAudioPCMBuffer *buffer = [[AVAudioPCMBuffer alloc] initWithPCMFormat:processingFormat frameCapacity:chunkFrames];
    if (!buffer) {
        [[NSFileManager defaultManager] removeItemAtURL:tempURL error:nil];
        return nil;
    }

    const int16_t *src = (const int16_t *)pcmData.bytes;
    NSUInteger offset = 0;
    BOOL writeOK = YES;
    while (offset < totalSamples) {
        AVAudioFrameCount frames = (AVAudioFrameCount)MIN((NSUInteger)chunkFrames, totalSamples - offset);
        buffer.frameLength = frames;
        float *dst = buffer.floatChannelData[0];
        for (AVAudioFrameCount i = 0; i < frames; i++) {
            dst[i] = (float)src[offset + i] / 32768.0f;
        }
        if (![file writeFromBuffer:buffer error:&error] || error) {
            writeOK = NO;
            break;
        }
        offset += frames;
    }
    file = nil;

    NSData *encoded = writeOK ? [NSData dataWithContentsOfURL:tempURL] : nil;
    [[NSFileManager defaultManager] removeItemAtURL:tempURL error:nil];
    return (encoded.length > 0) ? encoded : nil;
}

static NSMutableData * _Nullable OpusDecodeToMono48kInt16PCM(NSData *audioData) {
    if (audioData.length == 0) {
        return [NSMutableData data];
    }
    NSString *ext = OpusDetectAudioExtension(audioData, @"m4a");
    NSString *tempPath = [NSTemporaryDirectory() stringByAppendingPathComponent:
        [NSString stringWithFormat:@"openprogram-decode-%@.%@", [[NSUUID UUID] UUIDString], ext]];
    NSURL *tempURL = [NSURL fileURLWithPath:tempPath];
    if (![audioData writeToURL:tempURL atomically:YES]) {
        return nil;
    }

    NSError *error = nil;
    AVAudioFile *inputFile = [[AVAudioFile alloc] initForReading:tempURL error:&error];
    if (!inputFile || error) {
        [[NSFileManager defaultManager] removeItemAtURL:tempURL error:nil];
        return nil;
    }

    AVAudioFormat *sourceFormat = inputFile.processingFormat;
    AVAudioFormat *targetFormat = [[AVAudioFormat alloc] initWithCommonFormat:AVAudioPCMFormatInt16
                                                                   sampleRate:kOpusSampleRate
                                                                     channels:1
                                                                  interleaved:YES];
    AVAudioConverter *converter = [[AVAudioConverter alloc] initFromFormat:sourceFormat toFormat:targetFormat];
    if (!converter) {
        [[NSFileManager defaultManager] removeItemAtURL:tempURL error:nil];
        return nil;
    }

    NSMutableData *pcmOut = [NSMutableData data];
    const AVAudioFrameCount capacity = 4096;
    AVAudioPCMBuffer *inputBuffer = [[AVAudioPCMBuffer alloc] initWithPCMFormat:sourceFormat frameCapacity:capacity];
    AVAudioPCMBuffer *outputBuffer = [[AVAudioPCMBuffer alloc] initWithPCMFormat:targetFormat frameCapacity:capacity];

    __block BOOL eof = NO;
    while (!eof) {
        outputBuffer.frameLength = 0;
        NSError *convertError = nil;
        AVAudioConverterOutputStatus status = [converter convertToBuffer:outputBuffer
                                                                   error:&convertError
                                                      withInputFromBlock:^AVAudioBuffer * _Nullable(AVAudioPacketCount inNumberOfPackets, AVAudioConverterInputStatus *outStatus) {
            if (eof) {
                *outStatus = AVAudioConverterInputStatus_EndOfStream;
                return nil;
            }
            NSError *readError = nil;
            inputBuffer.frameLength = 0;
            if (![inputFile readIntoBuffer:inputBuffer frameCount:capacity error:&readError] || inputBuffer.frameLength == 0) {
                eof = YES;
                *outStatus = AVAudioConverterInputStatus_EndOfStream;
                return nil;
            }
            *outStatus = AVAudioConverterInputStatus_HaveData;
            return inputBuffer;
        }];

        if (outputBuffer.frameLength > 0 && outputBuffer.int16ChannelData != NULL) {
            [pcmOut appendBytes:outputBuffer.int16ChannelData[0]
                         length:(NSUInteger)outputBuffer.frameLength * sizeof(int16_t)];
        }
        if (status == AVAudioConverterOutputStatus_EndOfStream || status == AVAudioConverterOutputStatus_Error || convertError) {
            break;
        }
    }

    inputFile = nil;
    [[NSFileManager defaultManager] removeItemAtURL:tempURL error:nil];
    return pcmOut;
}

@interface TGDataItem () {
    NSMutableData *_storage;
}
@end

@implementation TGDataItem

- (instancetype)init {
    self = [super init];
    if (self) {
        _storage = [[NSMutableData alloc] init];
    }
    return self;
}

- (instancetype)initWithData:(NSData *)data {
    self = [super init];
    if (self) {
        _storage = data ? [data mutableCopy] : [[NSMutableData alloc] init];
    }
    return self;
}

- (void)appendData:(NSData *)data {
    if (!data || data.length == 0) {
        return;
    }
    @synchronized (self) {
        [_storage appendData:data];
    }
}

- (bool)replaceData:(NSData *)data {
    @synchronized (self) {
        [_storage setData:(data ?: [NSData data])];
    }
    return true;
}

- (NSData *)data {
    @synchronized (self) {
        return [_storage copy];
    }
}

@end

@interface TGOggOpusWriter () {
    TGDataItem *_dataItem;
    NSMutableData *_pcmBuffer;
    NSUInteger _sampleCount;
    NSUInteger _encodedByteCount;
    BOOL _finished;
}
@end

@implementation TGOggOpusWriter

- (instancetype)init {
    self = [super init];
    if (self) {
        _pcmBuffer = [[NSMutableData alloc] init];
    }
    return self;
}

- (bool)beginWithDataItem:(TGDataItem *)dataItem {
    if (!dataItem) {
        return false;
    }
    _dataItem = dataItem;
    _pcmBuffer = [[NSMutableData alloc] init];
    _sampleCount = 0;
    _encodedByteCount = 0;
    _finished = NO;
    return true;
}

- (bool)beginAppendWithDataItem:(TGDataItem *)dataItem {
    if (!dataItem) {
        return false;
    }
    _dataItem = dataItem;
    NSData *existing = [dataItem data];
    NSMutableData *decoded = existing.length > 0 ? OpusDecodeToMono48kInt16PCM(existing) : nil;
    _pcmBuffer = decoded ?: [[NSMutableData alloc] init];
    _sampleCount = _pcmBuffer.length / sizeof(int16_t);
    _encodedByteCount = existing.length;
    _finished = NO;
    return true;
}

- (bool)writeFrame:(uint8_t * _Nullable)framePcmBytes frameByteCount:(NSUInteger)frameByteCount {
    if (_finished || !_dataItem) {
        return false;
    }
    if (framePcmBytes != NULL && frameByteCount > 0) {
        [_pcmBuffer appendBytes:framePcmBytes length:frameByteCount];
        _sampleCount += frameByteCount / sizeof(int16_t);
        return true;
    }
    _finished = YES;
    NSData *encoded = OpusEncodeM4AData(_pcmBuffer);
    if (!encoded && _pcmBuffer.length > 0) {
        encoded = OpusBuildWavData(_pcmBuffer, (uint32_t)kOpusSampleRate);
    }
    if (!encoded) {
        _encodedByteCount = 0;
        return false;
    }
    [_dataItem replaceData:encoded];
    _encodedByteCount = encoded.length;
    return true;
}

- (NSUInteger)encodedBytes {
    if (_encodedByteCount > 0) {
        return _encodedByteCount;
    }
    // Estimate ~48 kbps AAC size while recording before final flush.
    return (NSUInteger)((double)_sampleCount / kOpusSampleRate * 6000.0);
}

- (NSTimeInterval)encodedDuration {
    return (NSTimeInterval)_sampleCount / kOpusSampleRate;
}

- (NSDictionary *)pause {
    NSUInteger samples = _sampleCount;
    if (!_finished && _dataItem && _pcmBuffer.length > 0) {
        NSData *encoded = OpusEncodeM4AData(_pcmBuffer);
        if (!encoded) {
            encoded = OpusBuildWavData(_pcmBuffer, (uint32_t)kOpusSampleRate);
        }
        if (encoded) {
            [_dataItem replaceData:encoded];
            _encodedByteCount = encoded.length;
        }
    }
    return @{ @"sampleCount": @(samples) };
}

- (bool)resumeWithDataItem:(TGDataItem *)dataItem encoderState:(NSDictionary *)state {
    if (![self beginAppendWithDataItem:dataItem]) {
        return false;
    }
    NSNumber *savedSamples = [state objectForKey:@"sampleCount"];
    if (_sampleCount == 0 && [savedSamples isKindOfClass:[NSNumber class]]) {
        _sampleCount = [savedSamples unsignedIntegerValue];
    }
    return true;
}

@end

@implementation OggOpusFrame
@end

@interface OggOpusReader () {
    NSMutableData *_pcmData;
    NSUInteger _readOffset;
}
@end

@implementation OggOpusReader

- (instancetype _Nullable)initWithPath:(NSString *)path {
    self = [super init];
    if (!self) {
        return nil;
    }
    if (path.length == 0) {
        return nil;
    }
    NSData *raw = [NSData dataWithContentsOfFile:path];
    NSMutableData *decoded = raw.length > 0 ? OpusDecodeToMono48kInt16PCM(raw) : nil;
    if (!decoded || decoded.length == 0) {
        return nil;
    }
    _pcmData = decoded;
    _readOffset = 0;
    return self;
}

- (int32_t)read:(void *)pcmData bufSize:(int)bufSize {
    if (!pcmData || bufSize <= 0 || !_pcmData || _readOffset >= _pcmData.length) {
        return 0;
    }
    NSUInteger available = _pcmData.length - _readOffset;
    NSUInteger toCopy = MIN((NSUInteger)bufSize, available);
    memcpy(pcmData, (const uint8_t *)_pcmData.bytes + _readOffset, toCopy);
    _readOffset += toCopy;
    return (int32_t)toCopy;
}

+ (NSArray<OggOpusFrame *> * _Nullable)extractFrames:(NSData *)data {
    return nil;
}

@end
