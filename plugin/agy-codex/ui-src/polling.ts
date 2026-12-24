// 列表、轨迹、更新和 CLI 各自计数，避免一个接口成功掩盖另一个接口的连续故障。
const DELAYS = [2000, 4000, 8000, 15000, 30000];

export class PollBackoff {
  failures = 0;

  constructor(private readonly onChange?: () => void) {}

  fail(): void {
    this.failures++;
    this.onChange?.();
  }

  reset(): void {
    if (!this.failures) return;
    this.failures = 0;
    this.onChange?.();
  }

  delay(normalMs: number): number {
    return this.failures ? DELAYS[Math.min(this.failures, DELAYS.length) - 1] : normalMs;
  }
}
