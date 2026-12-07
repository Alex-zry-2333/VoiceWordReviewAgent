/**
 * 文档朗读器 — 读取 Word 原文并通过 TTS 朗读
 * 
 * 核心设计原则：
 * 1. 朗读的是 Word 当前原文，不经过大模型重新生成
 * 2. 支持随时打断、暂停、继续、跳段
 * 3. 朗读位置与 Word 视图同步（滚动+高亮）
 * 4. 声学回声消除，防止 TTS 被麦克风重新采集
 * 
 * @module reader/document-reader
 */

import { EventEmitter } from 'events';

// ============================================================================
// 朗读状态
// ============================================================================

export enum ReaderState {
  IDLE = 'idle',
  INITIALIZING = 'initializing',
  READING = 'reading',
  PAUSED = 'paused',
  INTERRUPTED = 'interrupted',
  STOPPED = 'stopped',
  ERROR = 'error',
}

/** 朗读位置 */
export interface ReadPosition {
  paragraphIndex: number;
  charOffset: number;
  /** 段落内进度 0-1 */
  paragraphProgress: number;
  /** 全文进度 0-1 */
  overallProgress: number;
}

/** 朗读配置 */
export interface ReaderConfig {
  /** TTS 引擎 */
  engine: 'system_speech' | 'edge_tts' | 'cosyvoice';
  /** 语速（-10 到 10，System.Speech 为 -10..10） */
  rate: number;
  /** 音量 0-100 */
  volume: number;
  /** 音色名称 */
  voice?: string;
  /** 段落间停顿 ms */
  paragraphPauseMs: number;
  /** 是否同步 Word 视图 */
  syncWordView: boolean;
  /** 是否启用回声消除 */
  enableAEC: boolean;
  /** 打断检测灵敏度 0-1 */
  interruptionSensitivity: number;
}

export const DEFAULT_READER_CONFIG: ReaderConfig = {
  engine: 'system_speech',
  rate: -1,
  volume: 80,
  voice: 'Microsoft Huihui Desktop',  // 中文女声
  paragraphPauseMs: 500,
  syncWordView: true,
  enableAEC: true,
  interruptionSensitivity: 0.7,
};

// ============================================================================
// TTS 引擎接口
// ============================================================================

export interface TtsEngine {
  /** 初始化 */
  initialize(config: ReaderConfig): Promise<void>;
  /** 朗读文本（异步，可被 interrupt() 打断） */
  speak(text: string, position?: ReadPosition): Promise<void>;
  /** 暂停 */
  pause(): void;
  /** 继续 */
  resume(): void;
  /** 停止当前朗读 */
  stop(): void;
  /** 立即打断（不等当前句结束） */
  interrupt(): void;
  /** 是否正在朗读 */
  isSpeaking(): boolean;
  /** 获取可用的语音列表 */
  getVoices(): string[];
  /** 设置回调 */
  onStateChange(callback: (state: string) => void): void;
  /** 朗读进度回调 */
  onProgress(callback: (position: ReadPosition) => void): void;
}

// ============================================================================
// 文档内容提供者
// ============================================================================

export interface DocumentContentProvider {
  /** 获取文档纯文本 */
  getText(): Promise<string>;
  /** 按段落获取文本 */
  getParagraph(index: number): Promise<string>;
  /** 获取段落总数 */
  getParagraphCount(): Promise<number>;
  /** 获取所有段落 */
  getAllParagraphs(): Promise<string[]>;
  /** 高亮指定段落（非持久化） */
  highlightParagraph?(index: number): Promise<void>;
  /** 滚动到指定段落 */
  scrollToParagraph?(index: number): Promise<void>;
  /** 清除高亮 */
  clearHighlight?(): Promise<void>;
}

// ============================================================================
// 打断检测器
// ============================================================================

export interface InterruptionDetector {
  /** 开始监听打断 */
  start(onInterrupt: () => void): void;
  /** 停止监听 */
  stop(): void;
  /** 是否正在监听 */
  isActive(): boolean;
}

/** 基于 VAD 的打断检测器（简化实现） */
export class VadInterruptionDetector implements InterruptionDetector {
  private active = false;
  private callback: (() => void) | null = null;
  private audioLevelThreshold: number;
  private minDurationMs: number;
  private detectionTimer: ReturnType<typeof setTimeout> | null = null;

  constructor(sensitivity: number = 0.7) {
    // 灵敏度越高，阈值越低（越容易触发）
    this.audioLevelThreshold = 1 - sensitivity;
    this.minDurationMs = 200; // 最短人声持续时间
  }

  start(onInterrupt: () => void): void {
    this.callback = onInterrupt;
    this.active = true;
    // 实际实现中，这里会启动 AudioWorklet 分析麦克风输入
    // 检测到持续人声超过 minDurationMs 时触发 callback
  }

  stop(): void {
    this.active = false;
    this.callback = null;
    if (this.detectionTimer) {
      clearTimeout(this.detectionTimer);
      this.detectionTimer = null;
    }
  }

  isActive(): boolean {
    return this.active;
  }

  /** 供外部调用的模拟打断（测试用） */
  simulateInterrupt(): void {
    if (this.active && this.callback) {
      this.callback();
    }
  }
}

// ============================================================================
// 声学回声消除（AEC）
// ============================================================================

/**
 * AEC 管理器 — 防止 TTS 声音被麦克风重新采集
 * 
 * 实现方式：
 * 1. 软件 AEC：WebRTC AEC 模块 / NLMS 自适应滤波
 * 2. 硬件 AEC：操作系统级回声消除（Windows AEC）
 * 3. 简单模式：TTS 播放时暂停 ASR（不推荐，会漏掉打断）
 */
export class AecManager {
  private enabled: boolean;
  private mode: 'software' | 'hardware' | 'pause_asr';
  private referenceSignal: Float32Array | null = null;

  constructor(enabled: boolean = true, mode: 'software' | 'hardware' | 'pause_asr' = 'hardware') {
    this.enabled = enabled;
    this.mode = mode;
  }

  /** 提供 TTS 参考信号（用于软件 AEC） */
  provideReferenceSignal(signal: Float32Array): void {
    if (this.mode === 'software') {
      this.referenceSignal = signal;
    }
  }

  /** 处理麦克风输入帧 */
  processFrame(micFrame: Float32Array): Float32Array {
    if (!this.enabled) return micFrame;

    if (this.mode === 'software' && this.referenceSignal) {
      // NLMS 自适应滤波消除回声
      return this.nlmsCancel(micFrame, this.referenceSignal);
    }

    // hardware 模式：依赖操作系统 AEC
    // pause_asr 模式：由上层控制 ASR 暂停
    return micFrame;
  }

  /** NLMS 自适应滤波 */
  private nlmsCancel(mic: Float32Array, reference: Float32Array): Float32Array {
    const output = new Float32Array(mic.length);
    const filterLength = 128;
    const filter = new Float32Array(filterLength);
    let mu = 0.01; // 步长

    for (let i = 0; i < mic.length; i++) {
      // 计算滤波器输出
      let estimatedEcho = 0;
      for (let j = 0; j < Math.min(filterLength, i + 1); j++) {
        const refIdx = i - j;
        if (refIdx >= 0 && refIdx < reference.length) {
          estimatedEcho += filter[j] * reference[refIdx];
        }
      }

      // 误差 = 麦克风信号 - 估计的回声
      output[i] = mic[i] - estimatedEcho;

      // NLMS 权重更新
      let power = 0;
      for (let j = 0; j < filterLength; j++) {
        const refIdx = i - j;
        if (refIdx >= 0 && refIdx < reference.length) {
          power += reference[refIdx] * reference[refIdx];
        }
      }
      const norm = power + 1e-10;

      for (let j = 0; j < filterLength; j++) {
        const refIdx = i - j;
        if (refIdx >= 0 && refIdx < reference.length) {
          filter[j] += (mu * output[i] * reference[refIdx]) / norm;
        }
      }
    }

    return output;
  }
}

// ============================================================================
// 文档朗读器
// ============================================================================

export class DocumentReader extends EventEmitter {
  private state: ReaderState = ReaderState.IDLE;
  private config: ReaderConfig;
  private ttsEngine: TtsEngine | null = null;
  private docProvider: DocumentContentProvider;
  private interruptionDetector: InterruptionDetector | null = null;
  private aecManager: AecManager;

  // 朗读进度
  private currentPosition: ReadPosition = {
    paragraphIndex: 0,
    charOffset: 0,
    paragraphProgress: 0,
    overallProgress: 0,
  };

  private paragraphs: string[] = [];
  private totalChars: number = 0;
  private charsRead: number = 0;
  private startParagraph: number = 0;

  constructor(
    docProvider: DocumentContentProvider,
    config: Partial<ReaderConfig> = {},
  ) {
    super();
    this.docProvider = docProvider;
    this.config = { ...DEFAULT_READER_CONFIG, ...config };
    this.aecManager = new AecManager(this.config.enableAEC);
  }

  /** 设置 TTS 引擎 */
  setTtsEngine(engine: TtsEngine): void {
    this.ttsEngine = engine;
    this.ttsEngine.onStateChange((state) => {
      this.emit('ttsState', state);
    });
    this.ttsEngine.onProgress((pos) => {
      this.updatePosition(pos);
    });
  }

  /** 设置打断检测器 */
  setInterruptionDetector(detector: InterruptionDetector): void {
    this.interruptionDetector = detector;
  }

  /** 获取当前状态 */
  getState(): ReaderState {
    return this.state;
  }

  /** 获取当前位置 */
  getPosition(): ReadPosition {
    return { ...this.currentPosition };
  }

  /**
   * 开始朗读
   * @param fromParagraph 起始段落（0-based，undefined 从头开始）
   */
  async start(fromParagraph?: number): Promise<void> {
    if (this.state === ReaderState.READING) {
      throw new Error('Already reading');
    }

    if (!this.ttsEngine) {
      throw new Error('TTS engine not set');
    }

    this.state = ReaderState.INITIALIZING;
    this.emit('stateChanged', this.state);

    try {
      // 加载文档内容
      this.paragraphs = await this.docProvider.getAllParagraphs();
      this.totalChars = this.paragraphs.reduce((sum, p) => sum + p.length, 0);
      this.charsRead = 0;
      this.startParagraph = fromParagraph ?? 0;

      // 初始化 TTS
      await this.ttsEngine.initialize(this.config);

      // 启动打断检测
      if (this.interruptionDetector && this.config.enableAEC !== false) {
        this.interruptionDetector.start(() => {
          this.handleInterruption();
        });
      }

      // 开始朗读
      this.state = ReaderState.READING;
      this.emit('stateChanged', this.state);
      this.emit('started', { fromParagraph: this.startParagraph });

      await this.readFrom(this.startParagraph);
    } catch (error) {
      this.state = ReaderState.ERROR;
      this.emit('error', error);
      throw error;
    }
  }

  /** 从指定段落开始朗读 */
  private async readFrom(paragraphIndex: number): Promise<void> {
    for (let i = paragraphIndex; i < this.paragraphs.length; i++) {
      if (this.state !== ReaderState.READING) break;

      const text = this.paragraphs[i];
      if (!text.trim()) continue; // 跳过空段

      // 更新位置
      this.currentPosition.paragraphIndex = i;
      this.currentPosition.charOffset = 0;
      this.currentPosition.paragraphProgress = 0;
      this.currentPosition.overallProgress = this.totalChars > 0 ? this.charsRead / this.totalChars : 0;

      // Word 视图同步
      if (this.config.syncWordView) {
        await this.docProvider.highlightParagraph?.(i);
        await this.docProvider.scrollToParagraph?.(i);
      }

      this.emit('paragraphStarted', { index: i, text });

      // 朗读当前段落
      await this.ttsEngine!.speak(text, this.currentPosition);

      // 段落间停顿
      if (this.config.paragraphPauseMs > 0 && i < this.paragraphs.length - 1) {
        await this.sleep(this.config.paragraphPauseMs);
      }

      this.charsRead += text.length;
    }

    // 朗读完成
    if (this.state === ReaderState.READING) {
      this.state = ReaderState.STOPPED;
      this.emit('completed');
      this.emit('stateChanged', this.state);
    }
  }

  /** 暂停 */
  pause(): void {
    if (this.state === ReaderState.READING) {
      this.state = ReaderState.PAUSED;
      this.ttsEngine?.pause();
      this.emit('paused');
      this.emit('stateChanged', this.state);
    }
  }

  /** 继续 */
  resume(): void {
    if (this.state === ReaderState.PAUSED || this.state === ReaderState.INTERRUPTED) {
      this.state = ReaderState.READING;
      this.ttsEngine?.resume();
      this.emit('resumed');
      this.emit('stateChanged', this.state);
    }
  }

  /** 从指定段落恢复 */
  async resumeFrom(paragraphIndex: number): Promise<void> {
    this.pause();
    this.startParagraph = paragraphIndex;
    this.state = ReaderState.READING;
    this.ttsEngine?.stop();
    this.emit('stateChanged', this.state);
    await this.readFrom(paragraphIndex);
  }

  /** 停止 */
  stop(): void {
    this.state = ReaderState.STOPPED;
    this.ttsEngine?.stop();
    this.interruptionDetector?.stop();
    this.docProvider.clearHighlight?.();
    this.emit('stopped');
    this.emit('stateChanged', this.state);
  }

  /** 处理打断 */
  private handleInterruption(): void {
    if (this.state === ReaderState.READING) {
      this.state = ReaderState.INTERRUPTED;
      this.ttsEngine?.interrupt();
      this.emit('interrupted');
      this.emit('stateChanged', this.state);
    }
  }

  /** 更新朗读位置 */
  private updatePosition(pos: ReadPosition): void {
    this.currentPosition = { ...this.currentPosition, ...pos };
    this.emit('progress', this.currentPosition);
  }

  /** 等待 */
  private sleep(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }
}

// ============================================================================
// Mock TTS 引擎（用于测试）
// ============================================================================

export class MockTtsEngine implements TtsEngine {
  private stateCallback: ((state: string) => void) | null = null;
  private progressCallback: ((pos: ReadPosition) => void) | null = null;
  private speaking = false;
  private speakLog: string[] = [];

  async initialize(_config: ReaderConfig): Promise<void> {
    this.stateCallback?.('initialized');
  }

  async speak(text: string, position?: ReadPosition): Promise<void> {
    this.speaking = true;
    this.speakLog.push(text);
    this.stateCallback?.('speaking');

    // 模拟朗读耗时（每字 1ms，测试加速）
    const duration = Math.min(text.length * 1, 100);
    const steps = 5;
    for (let i = 0; i <= steps; i++) {
      if (!this.speaking) break; // 被打断
      await this.sleep(duration / steps);
      this.progressCallback?.({
        paragraphIndex: position?.paragraphIndex ?? 0,
        charOffset: Math.floor((text.length * i) / steps),
        paragraphProgress: i / steps,
        overallProgress: position?.overallProgress ?? 0,
      });
    }

    this.speaking = false;
    this.stateCallback?.('idle');
  }

  pause(): void {
    this.stateCallback?.('paused');
  }

  resume(): void {
    this.stateCallback?.('resumed');
  }

  stop(): void {
    this.speaking = false;
    this.stateCallback?.('stopped');
  }

  interrupt(): void {
    this.speaking = false;
    this.stateCallback?.('interrupted');
  }

  isSpeaking(): boolean {
    return this.speaking;
  }

  getVoices(): string[] {
    return ['Microsoft Huihui Desktop', 'Microsoft Yaoyao Desktop'];
  }

  onStateChange(callback: (state: string) => void): void {
    this.stateCallback = callback;
  }

  onProgress(callback: (pos: ReadPosition) => void): void {
    this.progressCallback = callback;
  }

  /** 测试辅助 */
  getSpeakLog(): string[] {
    return this.speakLog;
  }

  clearLog(): void {
    this.speakLog = [];
  }

  private sleep(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }
}
