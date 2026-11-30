# Copyright 2026 Bob Ros
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time

from ament_index_python.packages import get_package_share_directory
import numpy as np

from rcl_interfaces.msg import ParameterDescriptor, ParameterType
import rclpy
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile
from std_msgs.msg import Bool, Int16MultiArray, String


"""Qwen3-TTS ROS 2 Node."""


class TTSnode(Node):
    """ROS node that provides an interface to Qwen3-TTS with streaming text aggregation."""

    def __init__(self):
        """Initialize the TTS node and its parameters."""
        super().__init__('tts')

        # Get package share directory for defaults
        try:
            package_share = get_package_share_directory('bob_q3tts')
        except Exception:
            package_share = ''
        self.config_dir = os.path.join(package_share, 'config') if package_share else ''
        self.supported_languages = []

        # 1. ROS Parameters - Core
        self.declare_parameter(
            'model_id',
            os.environ.get('Q3TTS_MODEL_ID', 'Qwen/Qwen3-TTS-12Hz-1.7B-Base'),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING,
                description='The model id of the Qwen3-TTS model to use.'
            )
        )
        self.declare_parameter(
            'model_dir',
            os.environ.get('Q3TTS_MODEL_DIR', os.path.join(os.getcwd(), 'models')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING,
                description='Local directory where models are stored/cached.'
            )
        )
        self.declare_parameter(
            'language',
            os.environ.get('Q3TTS_LANGUAGE', 'auto'),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING,
                description='Speech language (e.g. English, German, auto).'
            )
        )
        self.declare_parameter(
            'sentence_delimiters',
            (os.environ.get('Q3TTS_SENTENCE_DELIMITERS', '').split(',')
             if os.environ.get('Q3TTS_SENTENCE_DELIMITERS', '') else ['. ', '! ', '? ']),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING_ARRAY,
                description=('Delimiters that trigger sentence aggregation. '
                             'Use [''] to disable splitting.')
            )
        )
        self.declare_parameter(
            'flush_timeout',
            int(os.environ.get('Q3TTS_FLUSH_TIMEOUT', '700')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_INTEGER,
                description='Timeout in ms to flush the text buffer without a delimiter.'
            )
        )

        # 1. ROS Parameters - Generation (First Stage)
        self.declare_parameter(
            'do_sample',
            os.environ.get('Q3TTS_DO_SAMPLE', 'true').lower() == 'true',
            ParameterDescriptor(
                type=ParameterType.PARAMETER_BOOL,
                description='Whether to use sampling for the first stage.'
            )
        )
        self.declare_parameter(
            'temperature',
            float(os.environ.get('Q3TTS_TEMPERATURE', '0.9')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_DOUBLE,
                description='Sampling temperature for the first stage.'
            )
        )
        self.declare_parameter(
            'top_p',
            float(os.environ.get('Q3TTS_TOP_P', '1.0')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_DOUBLE,
                description='Top-p sampling for the first stage.'
            )
        )
        self.declare_parameter(
            'top_k',
            int(os.environ.get('Q3TTS_TOP_K', '50')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_INTEGER,
                description='Top-k sampling for the first stage.'
            )
        )
        self.declare_parameter(
            'repetition_penalty',
            float(os.environ.get('Q3TTS_REPETITION_PENALTY', '1.05')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_DOUBLE,
                description='Repetition penalty.'
            )
        )
        self.declare_parameter(
            'max_new_tokens',
            int(os.environ.get('Q3TTS_MAX_NEW_TOKENS', '1024')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_INTEGER,
                description=('Hard cap of audio codes per generation. The talker runs at '
                             '12 Hz code rate, so 1024 is ~85 s of speech. Without it the '
                             'checkpoint default (8192, ~11 min) lets a runaway generation '
                             'babble until EOS. 0 falls back to the checkpoint default.')
            )
        )

        # 1. ROS Parameters - Subtalker Generation (Second Stage)
        self.declare_parameter(
            'subtalker_dosample',
            os.environ.get('Q3TTS_SUBTALKER_DOSAMPLE', 'true').lower() == 'true',
            ParameterDescriptor(
                type=ParameterType.PARAMETER_BOOL,
                description='Whether to use sampling for the second stage.'
            )
        )
        self.declare_parameter(
            'subtalker_temperature',
            float(os.environ.get('Q3TTS_SUBTALKER_TEMPERATURE', '0.9')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_DOUBLE,
                description='Sampling temperature for the second stage.'
            )
        )
        self.declare_parameter(
            'subtalker_top_p',
            float(os.environ.get('Q3TTS_SUBTALKER_TOP_P', '1.0')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_DOUBLE,
                description='Top-p sampling for the second stage.'
            )
        )
        self.declare_parameter(
            'subtalker_top_k',
            int(os.environ.get('Q3TTS_TOP_K', '50')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_INTEGER,
                description='Top-k sampling for the second stage.'
            )
        )

        # 1. ROS Parameters - Voice Clone / ICL
        self.declare_parameter(
            'control_instructions',
            os.environ.get('Q3TTS_CONTROL_INSTRUCTIONS', ''),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING,
                description='Instructions to dynamically shape voice (bypasses voice cloning).'
            )
        )

        self.declare_parameter(
            'voice_ref_audio',
            os.environ.get(
                'Q3TTS_VOICE_REF_AUDIO',
                os.path.join(package_share, 'config', 'eva_24khz.wav')
            ),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING,
                description='Reference audio file for voice cloning.'
            )
        )
        self.declare_parameter(
            'voice_ref_text',
            os.environ.get(
                'Q3TTS_VOICE_REF_TEXT',
                os.path.join(package_share, 'config', 'voice_ref_text.txt')
            ),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING,
                description='Transcript or path to transcript text for reference audio.'
            )
        )

        # 1. ROS Parameters - Output
        self.declare_parameter(
            'play',
            os.environ.get('Q3TTS_PLAY', 'true').lower() == 'true',
            ParameterDescriptor(
                type=ParameterType.PARAMETER_BOOL,
                description='Whether to play the audio immediately.'
            )
        )
        self.declare_parameter(
            'player',
            os.environ.get('Q3TTS_PLAYER', 'sys'),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING,
                description='Audio player: "sys" or executable path (e.g. aplay).'
            )
        )
        self.declare_parameter(
            'audio_device',
            os.environ.get('Q3TTS_AUDIO_DEVICE', ''),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING,
                description='Device ID or name for sounddevice playback.'
            )
        )
        self.declare_parameter(
            'file_prefix',
            os.environ.get('Q3TTS_FILE_PREFIX', ''),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING,
                description='Prefix for saved audio files.'
            )
        )
        self.declare_parameter(
            'target_sample_rate',
            int(os.environ.get('Q3TTS_TARGET_SAMPLE_RATE', '0')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_INTEGER,
                description='Force resampling to this rate (0 for auto).'
            )
        )
        self.declare_parameter(
            'file_start_index',
            int(os.environ.get('Q3TTS_FILE_START_INDEX', '1')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_INTEGER,
                description='Starting index for saved audio files.'
            )
        )
        self.declare_parameter(
            'speaking_flag_delay',
            float(os.environ.get('Q3TTS_SPEAKING_FLAG_DELAY', '0.2')),
            ParameterDescriptor(
                type=ParameterType.PARAMETER_DOUBLE,
                description='Delay in seconds before setting speaking_flag to false.'
            )
        )

        # 2. State & Queues
        self.text_buffer = ''
        # Per-message voice settings that belong to the buffered text.
        self.buffer_overrides = {}
        self.last_text_time = self.get_clock().now()
        self.text_queue = queue.Queue()
        self.audio_queue = queue.Queue()
        self.lock = threading.Lock()
        self.declare_parameter(
            'substitute',
            [''],
            ParameterDescriptor(
                type=ParameterType.PARAMETER_STRING_ARRAY,
                description=('Array of [regex, replacement] pairs for text cleaning. '
                             'Use [""] for no replacement.')
            )
        )
        self.file_index = self.get_parameter('file_start_index').value
        self.inferred_target_sr = None
        self._is_speaking = False
        self._speaking_finish_time = 0.0  # Time in seconds (float)

        # 3. Subscriber & Publisher
        self.sub = self.create_subscription(
            String,
            'text',
            self.text_callback,
            1000
        )
        self.pub = self.create_publisher(
            String,
            'spoken_text',
            10
        )
        self.audio_pub = self.create_publisher(
            Int16MultiArray,
            'audio_raw',
            10
        )

        # 4. Speaking Flag (Transient Local / Latched)
        speaking_qos = QoSProfile(
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
            history=HistoryPolicy.KEEP_LAST,
            depth=1
        )
        self.speaking_pub = self.create_publisher(
            Bool,
            'speaking_flag',
            speaking_qos
        )
        # Initialize flag to False
        self.speaking_pub.publish(Bool(data=False))

        # 4. Initialization & Threading
        self.model = None
        self.sd = None
        self.sf = None
        self.torch = None
        self.get_logger().info('Loading Qwen3-TTS libraries and model...')

        try:
            # Set environment variables before model loading
            model_dir = self.get_parameter('model_dir').value
            os.environ['HF_HOME'] = model_dir
            os.environ['HUGGINGFACE_HUB_CACHE'] = model_dir

            # Import heavy libraries inside __init__
            import torch
            from qwen_tts import Qwen3TTSModel
            self.torch = torch

            # Try importing sounddevice for native playback
            try:
                import sounddevice as sd
                self.sd = sd
            except ImportError:
                self.sd = None

            self.model = Qwen3TTSModel.from_pretrained(
                self.get_parameter('model_id').value,
                device_map='cuda:0',
                dtype=torch.bfloat16,
                attn_implementation='flash_attention_2',
                cache_dir=model_dir
            )

            # Validate language
            requested_lang = self.get_parameter('language').value
            supported_langs = self.model.get_supported_languages()
            self.supported_languages = [lang.lower() for lang in supported_langs]
            if requested_lang.lower() != 'auto':
                if requested_lang.lower() not in self.supported_languages:
                    self.get_logger().error(
                        f"Unsupported language: '{requested_lang}'. Supported: {supported_langs}"
                    )
                    return

            self.get_logger().info('Model loaded successfully.')

        except Exception as e:
            self.get_logger().error(f'Failed to initialize TTS node: {e}')
            return

        self.tts_thread = threading.Thread(target=self.tts_loop, daemon=True)
        self.audio_thread = threading.Thread(target=self.audio_loop, daemon=True)

        self.tts_thread.start()
        self.audio_thread.start()

        # Timers
        self.flush_timer = self.create_timer(0.1, self.flush_timer_callback)
        # 20Hz monitor
        self.speaking_monitor_timer = self.create_timer(0.05, self.speaking_monitor_callback)

        self.get_logger().info("TTS Node ready and listening on topic 'text'.")

    def _get_sf(self):
        """Lazy load soundfile library."""
        if self.sf is None:
            try:
                import soundfile as sf
                self.sf = sf
            except ImportError as e:
                self.get_logger().error(f'Failed to import soundfile: {e}')
                raise e
        return self.sf

    def _parse_text_message(self, data):
        """
        Return (text, overrides) for a plain text or JSON input message.

        A payload that starts with ``{`` and parses as a JSON object is
        structured input: ``text`` is required, while ``voice_ref_audio``,
        ``voice_ref_text`` and ``language`` are optional per-message overrides.
        Every other payload is plain text with no overrides.
        """
        payload = data.strip()
        if payload.startswith('{'):
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                self.get_logger().warn(
                    'Message starts with "{" but is not valid JSON; '
                    'treating it as plain text.')
            else:
                if not isinstance(obj, dict):
                    self.get_logger().error(
                        'JSON input must be an object; dropping the message.')
                    return None, {}
                if not isinstance(obj.get('text'), str):
                    self.get_logger().error(
                        'JSON input has no string "text" field; dropping the message.')
                    return None, {}
                overrides = {}
                for key in ('voice_ref_audio', 'voice_ref_text', 'language'):
                    value = obj.get(key)
                    if value is None:
                        continue
                    if not isinstance(value, str):
                        self.get_logger().warn(
                            f'Ignoring non-string JSON field "{key}".')
                        continue
                    value = value.strip()
                    # An empty language falls back to the node parameter. An
                    # empty voice_ref_text is kept: it disables ICL for the
                    # message, so x-vector-only cloning is used.
                    if key == 'language' and not value:
                        continue
                    overrides[key] = value
                unknown = set(obj) - {
                    'text', 'voice_ref_audio', 'voice_ref_text', 'language'}
                if unknown:
                    self.get_logger().warn(
                        f'Ignoring unknown JSON fields: {sorted(unknown)}')
                return obj['text'], overrides
        return data, {}

    def _enqueue_sentence(self, sentence, overrides):
        """Apply substitutions and queue one sentence with its voice settings."""
        sentence = self._apply_substitutions(sentence.strip())
        if not sentence:
            return
        self.get_logger().info(f"Aggregated sentence: '{sentence}'")
        self.text_queue.put((sentence, dict(overrides)))

    def _enqueue_buffer(self, overrides):
        """Queue the buffered text as one sentence. Caller must hold self.lock."""
        sentence = self.text_buffer.strip()
        self.text_buffer = ''
        if sentence:
            self._enqueue_sentence(sentence, overrides)

    def text_callback(self, msg):
        """Aggregate incoming words/text into sentences based on delimiters."""
        delimiters = self.get_parameter('sentence_delimiters').value
        input_text, overrides = self._parse_text_message(msg.data)
        if input_text is None:
            return

        with self.lock:
            self.last_text_time = self.get_clock().now()

            # Buffered text must not inherit another message's voice settings.
            if overrides != self.buffer_overrides:
                self._enqueue_buffer(self.buffer_overrides)
                self.buffer_overrides = overrides

            self.text_buffer += input_text

            # Bypass aggregation completely if delimiters list is empty
            if not delimiters or (len(delimiters) == 1 and delimiters[0] == ''):
                # If we have something like [''], it will be handled by flush_timeout
                return

            # Process buffer for any of the delimiters using regex for robustness
            while True:
                earliest_match = None

                for d in delimiters:
                    if not d:
                        continue

                    try:
                        # Escape literal dots and marks if they look like simple strings,
                        # or just treat them as regex if they contain special chars.
                        # For safety with legacy config, we'll try to match the delimiter literally
                        # but allow any whitespace if it ends with a space.
                        pattern = d
                        if d.endswith(' '):
                            pattern = re.escape(d.rstrip()) + r'\s+'

                        match = re.search(pattern, self.text_buffer)
                        if match:
                            if earliest_match is None or match.start() < earliest_match.start():
                                earliest_match = match
                    except re.error as e:
                        self.get_logger().error(f"Invalid delimiter regex '{d}': {e}")
                        continue

                if earliest_match is None:
                    break

                # Extract sentence up to and including the matched delimiter
                split_point = earliest_match.end()
                sentence = self.text_buffer[:split_point].strip()
                self.text_buffer = self.text_buffer[split_point:]

                if sentence:
                    self._enqueue_sentence(sentence, self.buffer_overrides)

    def flush_timer_callback(self):
        """Flush the text buffer if the timeout has passed."""
        timeout_ms = self.get_parameter('flush_timeout').value
        if timeout_ms <= 0:
            return

        with self.lock:
            if not self.text_buffer:
                return

            now = self.get_clock().now()
            diff = (now - self.last_text_time).nanoseconds / 1e6
            if diff > timeout_ms:
                self._enqueue_buffer(self.buffer_overrides)

    def _apply_substitutions(self, text):
        """Apply regex-based substitutions to the text."""
        substitutes = self.get_parameter('substitute').value
        if not substitutes or (len(substitutes) == 1 and substitutes[0] == ''):
            return text

        # Input must be pairs of [regex, replacement]
        if len(substitutes) % 2 != 0:
            self.get_logger().warn('Substitute parameter has odd length. Last item ignored.')
            substitutes = substitutes[:-1]

        for i in range(0, len(substitutes), 2):
            pattern = substitutes[i]
            replacement = substitutes[i+1]
            try:
                text = re.sub(pattern, replacement, text)
            except re.error as e:
                self.get_logger().error(f"Regex error for pattern '{pattern}': {e}")

        return text.strip()

    def _resolve_ref_audio(self, value):
        """Resolve a reference audio path, allowing package config file names."""
        if not value or os.path.isabs(value) or os.path.isfile(value):
            return value
        candidate = os.path.join(self.config_dir, value) if self.config_dir else ''
        if candidate and os.path.isfile(candidate):
            return candidate
        return value

    def _resolve_ref_text(self, value):
        """Resolve a transcript file path or pass inline transcript text through."""
        if not value:
            return ''
        value = value.strip()
        if not value:
            return ''
        path = value
        if not os.path.isfile(path) and self.config_dir and not os.path.isabs(path):
            candidate = os.path.join(self.config_dir, path)
            if os.path.isfile(candidate):
                path = candidate
        if os.path.isfile(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    return f.read().strip()
            except OSError as e:
                self.get_logger().error(f'Failed to read ref_text {path}: {e}')
                return ''
        if os.path.isabs(value) or value.endswith('.txt'):
            self.get_logger().error(
                f'Voice reference transcript file not found: {value}')
            return ''
        return value

    def _resolve_language(self, value):
        """Validate a per-message language, falling back to the node default."""
        default = self.get_parameter('language').value
        if not value:
            return default
        if self.supported_languages and value.lower() not in self.supported_languages:
            self.get_logger().warn(
                f"Unsupported language '{value}' for this message; "
                f"using '{default}'.")
            return default
        return value

    def tts_loop(self):
        """Process the text queue and generate audio."""
        while rclpy.ok():
            try:
                # Wait for text with a timeout to allow checking rclpy.ok()
                text, overrides = self.text_queue.get(timeout=1.0)

                # Resolve parameters per-request to enable live tuning
                ref_audio = overrides.get('voice_ref_audio') or self.get_parameter(
                    'voice_ref_audio').value
                if 'voice_ref_text' in overrides:
                    ref_text_param = overrides['voice_ref_text']
                else:
                    ref_text_param = self.get_parameter('voice_ref_text').value
                language = self._resolve_language(overrides.get('language'))

                ref_audio = self._resolve_ref_audio(ref_audio)
                ref_text = self._resolve_ref_text(ref_text_param)

                if overrides:
                    self.get_logger().info(
                        f'Using message overrides: {sorted(overrides)}')
                self.get_logger().info(f"Generating audio for: '{text}' (Language: {language})")
                start_time = time.time()

                control_instructions = self.get_parameter('control_instructions').value

                if not control_instructions:
                    # Build voice clone prompt mode
                    # x_vector_only_mode=True if ref_text is empty, otherwise icl_mode=True
                    x_vector_mode = True if not ref_text else False

                    # Generate audio using the wrapper's voice cloning logic
                    wavs, sr = self.model.generate_voice_clone(
                        text=text,
                        language=language,
                        ref_audio=ref_audio,
                        ref_text=ref_text if ref_text else None,
                        x_vector_only_mode=x_vector_mode,
                        do_sample=self.get_parameter('do_sample').value,
                        temperature=self.get_parameter('temperature').value,
                        top_p=self.get_parameter('top_p').value,
                        top_k=self.get_parameter('top_k').value,
                        repetition_penalty=self.get_parameter('repetition_penalty').value,
                        subtalker_dosample=self.get_parameter('subtalker_dosample').value,
                        subtalker_temperature=self.get_parameter('subtalker_temperature').value,
                        subtalker_top_p=self.get_parameter('subtalker_top_p').value,
                        subtalker_top_k=self.get_parameter('subtalker_top_k').value,
                        # 0 => None => checkpoint generation_config default (8192)
                        max_new_tokens=self.get_parameter('max_new_tokens').value or None
                    )
                else:
                    self.get_logger().info(f"Using control instructions: '{control_instructions}'")

                    # Bypass the wrapper to call the core/base generative model directly
                    # Tokenize input text as assistant
                    input_text_fmt = self.model._build_assistant_text(text)
                    input_ids = self.model._tokenize_texts([input_text_fmt])

                    # Tokenize instructions
                    instruct_text_fmt = self.model._build_instruct_text(control_instructions)
                    instruct_ids = self.model._tokenize_texts([instruct_text_fmt])

                    # Merge generation sampling parameters
                    gen_kwargs = self.model._merge_generate_kwargs(
                        do_sample=self.get_parameter('do_sample').value,
                        temperature=self.get_parameter('temperature').value,
                        top_p=self.get_parameter('top_p').value,
                        top_k=self.get_parameter('top_k').value,
                        repetition_penalty=self.get_parameter('repetition_penalty').value,
                        subtalker_dosample=self.get_parameter('subtalker_dosample').value,
                        subtalker_temperature=self.get_parameter('subtalker_temperature').value,
                        subtalker_top_p=self.get_parameter('subtalker_top_p').value,
                        subtalker_top_k=self.get_parameter('subtalker_top_k').value,
                        # 0 => None => checkpoint generation_config default (8192)
                        max_new_tokens=self.get_parameter('max_new_tokens').value or None
                    )

                    # The exact signature of the base Qwen3TTSForConditionalGeneration generator:
                    # def generate(self, input_ids=None, instruct_ids=None, ref_ids=None,
                    #              voice_clone_prompt=None, languages=None, ...)
                    talker_codes_list, _ = self.model.model.generate(
                        input_ids=input_ids,
                        instruct_ids=instruct_ids,
                        languages=[language],
                        non_streaming_mode=False,
                        **gen_kwargs
                    )

                    # Decode the generated raw output tokens into waveform
                    wavs, sr = self.model.model.speech_tokenizer.decode(
                        [{'audio_codes': c} for c in talker_codes_list]
                    )

                latency = time.time() - start_time
                self.get_logger().info(f'Generated audio in {latency:.2f}s')

                # Push to audio queue (with text for feedback)
                self.audio_queue.put((wavs[0], sr, text))

                # Cleanup cache
                if self.torch and self.torch.cuda.is_available():
                    self.torch.cuda.empty_cache()

                self.text_queue.task_done()

            except queue.Empty:
                continue
            except Exception as e:
                self.get_logger().error(f'Error in TTS loop: {e}')

    def audio_loop(self):
        """Consume the audio queue for playback and storage."""
        while rclpy.ok():
            try:
                audio_data, sr, spoken_text = self.audio_queue.get(timeout=1.0)

                # 1. Save to file if prefix is provided
                file_prefix = self.get_parameter('file_prefix').value
                if file_prefix:
                    filename = f'{file_prefix}_{self.file_index:05d}.wav'
                    self._get_sf().write(filename, audio_data, sr)
                    self.get_logger().info(f'Saved audio to {filename}')
                    self.file_index += 1

                # 2. Publish text before starting playback
                msg = String()
                msg.data = spoken_text
                self.pub.publish(msg)
                self.get_logger().info(f"Speaking: '{spoken_text}'")

                # 3. Update Speaking Flag state
                duration = len(audio_data) / sr
                with self.lock:
                    now_seconds = self.get_clock().now().nanoseconds / 1e9
                    # Start of processing this chunk
                    self._speaking_finish_time = max(
                        self._speaking_finish_time, now_seconds) + duration
                    
                    if not self._is_speaking:
                        self._is_speaking = True
                        self.speaking_pub.publish(Bool(data=True))
                        self.get_logger().debug('Speaking started (speaking_flag -> True)')

                # 4. Stream raw audio if subscribed (Bridge for streamer)
                # NOTE: .tolist() and resampling can be VERY slow for long audio!
                if self.audio_pub.get_subscription_count() > 0:
                    try:
                        t_bridge_start = time.time()
                        stream_audio = self.resample_audio(audio_data, sr, 44100)
                        stream_int16 = (stream_audio * 32767).astype(np.int16)

                        audio_msg = Int16MultiArray()
                        audio_msg.data = stream_int16.flatten().tolist()
                        self.audio_pub.publish(audio_msg)
                        
                        bridge_dur = time.time() - t_bridge_start
                        if bridge_dur > 0.5:
                            self.get_logger().warn(f'Audio bridge processing took {bridge_dur:.2f}s!')
                    except Exception as e:
                        self.get_logger().error(f'Failed to stream raw audio: {e}')

                # 5. Play if enabled
                if self.get_parameter('play').value:
                    self.play_audio(audio_data, sr)
                    # After physical playback finished, update the timestamp to the actual NOW
                    with self.lock:
                        actual_now = self.get_clock().now().nanoseconds / 1e9
                        self._speaking_finish_time = actual_now
                        self.get_logger().debug(f'Playback finished, flag will reset in {self.get_parameter("speaking_flag_delay").value}s')

                self.audio_queue.task_done()

            except queue.Empty:
                continue
            except Exception as e:
                self.get_logger().error(f'Error in audio loop: {e}')

    def play_audio(self, audio_data, sr):
        """Play audio using native library or configured executable."""
        player = self.get_parameter('player').value

        if player == 'sys':
            # Use Python-native library (sounddevice)
            if self.sd is not None:
                # 1. Resolve target sample rate
                # (explicit param > inferred working rate > model native)
                target_sr = self.get_parameter('target_sample_rate').value
                if target_sr <= 0 and self.inferred_target_sr:
                    target_sr = self.inferred_target_sr

                if target_sr > 0 and target_sr != sr:
                    audio_data = self.resample_audio(audio_data, sr, target_sr)
                    sr = target_sr

                # 2. Attempt playback
                try:
                    self._do_native_play(audio_data, sr)
                except Exception as e:
                    # If auto-resample failed or was invalid, try 48000 (standard for HDMI)
                    if 'Invalid sample rate' in str(e) and sr != 48000:
                        self.get_logger().warn(
                            f'Playback at {sr}Hz failed. Retrying at 48000Hz fallback.'
                        )
                        resampled_data = self.resample_audio(audio_data, sr, 48000)
                        try:
                            self._do_native_play(resampled_data, 48000)
                            # If fallback succeeded, remember this for next time
                            self.inferred_target_sr = 48000
                            self.get_logger().info('Sticky sample rate set to 48000Hz.')
                            return
                        except Exception as e2:
                            self.get_logger().error(f'Retry at 48000Hz failed: {e2}')

                    self.get_logger().warn(f'Native playback failed: {e}. Falling back to aplay.')
                    self._play_with_executable('aplay', audio_data, sr)
            else:
                self.get_logger().warn('sounddevice not installed. Falling back to aplay.')
                self._play_with_executable('aplay', audio_data, sr)
        else:
            # Use configured external player
            self._play_with_executable(player, audio_data, sr)

    def _do_native_play(self, audio_data, sr):
        """Perform native audio playback using sounddevice."""
        device = self.get_parameter('audio_device').value
        if device:
            try:
                device = int(device)
            except ValueError:
                pass
            self.sd.play(audio_data, sr, device=device)
        else:
            self.sd.play(audio_data, sr)
        self.sd.wait()

    def resample_audio(self, audio_data, orig_sr, target_sr):
        """Resample audio data using librosa if available, else linear interpolation."""
        try:
            import librosa
            return librosa.resample(audio_data, orig_sr=orig_sr, target_sr=target_sr)
        except ImportError:
            self.get_logger().warn('librosa not installed. Using simple numpy interpolation.')
            duration = len(audio_data) / orig_sr
            num_samples = int(duration * target_sr)
            return np.interp(
                np.linspace(0, len(audio_data), num_samples),
                np.arange(len(audio_data)),
                audio_data
            ).astype(audio_data.dtype)

    def _play_with_executable(self, executable, audio_data, sr):
        """Play audio using an external command."""
        temp_file_path = None
        try:
            # Use a standard python library for cross-platform temporary files
            with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as ntf:
                temp_file_path = ntf.name

            # Write audio to the temporary file
            self._get_sf().write(temp_file_path, audio_data, sr)

            # Run the external player
            subprocess.run(
                [executable, temp_file_path],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
        except Exception as e:
            self.get_logger().error(f'Playback with {executable} failed: {e}')
        finally:
            # Clean up the temporary file
            if temp_file_path and os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except Exception as e:
                    self.get_logger().warn(f'Failed to remove temp file {temp_file_path}: {e}')

    def speaking_monitor_callback(self):
        """Monitor the speaking duration and reset flag after delay."""
        if not self._is_speaking:
            return

        now_seconds = self.get_clock().now().nanoseconds / 1e9
        delay = self.get_parameter('speaking_flag_delay').value

        with self.lock:
            diff = (self._speaking_finish_time + delay) - now_seconds
            if diff < 0:
                self._is_speaking = False
                self.speaking_pub.publish(Bool(data=False))
                self._speaking_finish_time = 0.0
                self.get_logger().info('Speaking finished (speaking_flag -> False)')
            elif diff < 2.0: # Only log if close to finishing, to avoid spam
                self.get_logger().debug(f'Speaking flag still active. Reset in {diff:.2f}s')


def main(args=None):
    """Start the TTS node."""
    import argparse
    parser = argparse.ArgumentParser(
        description='ROS node that provides an interface to Qwen3-TTS '
                    'with streaming text aggregation.',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    parser.add_argument(
        '-l', '--list', action='store_true', help='list available audodevices')
    parsed, remaining = parser.parse_known_args()

    if parsed.list:
        import sounddevice as sd
        print(sd.query_devices())
        parser.exit(0)

    rclpy.init(args=args)
    node = TTSnode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        node.get_logger().info('Shutting down node...')
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
