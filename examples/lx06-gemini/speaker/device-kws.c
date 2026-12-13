/* Local LX06 keyword detector. No network, shell or audio persistence.
 * Consumes A113 S32_LE mono at 16 kHz and emits one approved mode on a hit.
 */
#include "c-api.h"
#include <stdint.h>
#include <stdio.h>
#include <string.h>

enum { BLOCK = 1280, HISTORY = 16 };
static const char *const modes[] = {"live", "text", "audio", "both", "agent"};

static const char *allowed(const char *label) {
    for (size_t i = 0; i < sizeof modes / sizeof modes[0]; ++i) {
        if (strcmp(label, modes[i]) == 0) return modes[i];
    }
    return NULL;
}

/* Compare the end of the keyword with the preceding speech. The detector
 * has right context, so the last three blocks are already after most words.
 * Reject continuing speech instead of activating on e.g. 小爱听歌. */
static int quiet_tail(const float *energy) {
    float peak = 0, floor = energy[0];
    for (int i = 0; i < HISTORY - 3; ++i) {
        if (energy[i] > peak) peak = energy[i];
        if (energy[i] < floor) floor = energy[i];
    }
    float limit = peak * 0.025f + floor * 3.0f;
    return peak > floor * 2.0f && energy[HISTORY - 1] <= limit &&
           energy[HISTORY - 2] <= limit && energy[HISTORY - 3] <= limit;
}

static const char *detect(const SherpaOnnxKeywordSpotter *spotter,
                          const SherpaOnnxOnlineStream *stream) {
    int32_t input[BLOCK];
    float samples[BLOCK], energy[HISTORY] = {0};
    const char *pending = NULL;
    int confirm = 0;
    float limit = 0;
    unsigned blocks = 0;
    while (fread(input, sizeof(*input), BLOCK, stdin) == BLOCK) {
        float power = 0;
        for (int i = 0; i < BLOCK; ++i) {
            int32_t value = input[i] >> 8;
            if (value > 32767) value = 32767;
            if (value < -32768) value = -32768;
            samples[i] = value / 32768.0f;
            power += samples[i] * samples[i];
        }
        memmove(energy, energy + 1, sizeof(float) * (HISTORY - 1));
        energy[HISTORY - 1] = power / BLOCK;
        if (pending && energy[HISTORY - 1] > limit) pending = NULL;
        SherpaOnnxOnlineStreamAcceptWaveform(stream, 16000, samples, BLOCK);
        while (SherpaOnnxIsKeywordStreamReady(spotter, stream)) {
            SherpaOnnxDecodeKeywordStream(spotter, stream);
            const SherpaOnnxKeywordResult *result = SherpaOnnxGetKeywordResult(spotter, stream);
            if (!result) return NULL;
            if (result->keyword && result->keyword[0]) {
                const char *hit = allowed(result->keyword);
                if (!hit || pending || !quiet_tail(energy)) {
                    pending = NULL;
                } else {
                    pending = hit;
                    confirm = 4;
                    limit = (energy[HISTORY - 1] + energy[HISTORY - 2]) * 1.8f + 0.0002f;
                }
                SherpaOnnxResetKeywordStream(spotter, stream);
            }
            SherpaOnnxDestroyKeywordResult(result);
        }
        /* Only signal readiness after reading real PCM and feeding the model.
         * This file in private tmpfs contains a counter, never audio. */
        if (blocks++ % 25 == 0) {
            FILE *beat = fopen(".beat", "w");
            if (!beat) return NULL;
            fprintf(beat, "%u\n", blocks);
            if (fclose(beat) != 0) return NULL;
        }
        if (pending && --confirm == 0) return pending;
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    SherpaOnnxKeywordSpotterConfig config = {0};
    config.feat_config.sample_rate = 16000;
    config.feat_config.feature_dim = 80;
    config.model_config.transducer.encoder = "encoder.onnx";
    config.model_config.transducer.decoder = "decoder.onnx";
    config.model_config.transducer.joiner = "joiner.onnx";
    config.model_config.tokens = "tokens.txt";
    config.model_config.num_threads = 1;
    config.model_config.provider = "cpu";
    config.keywords_file = argv[1];
    config.max_active_paths = 8;
    config.num_trailing_blanks = 2;
    config.keywords_score = 2.0f;
    config.keywords_threshold = 0.18f;
    const SherpaOnnxKeywordSpotter *spotter = SherpaOnnxCreateKeywordSpotter(&config);
    if (!spotter) return 3;
    const SherpaOnnxOnlineStream *stream = SherpaOnnxCreateKeywordStream(spotter);
    const char *mode = stream ? detect(spotter, stream) : NULL;
    if (stream) SherpaOnnxDestroyOnlineStream(stream);
    SherpaOnnxDestroyKeywordSpotter(spotter);
    if (!mode) return 4;
    puts(mode);
    return 0;
}
