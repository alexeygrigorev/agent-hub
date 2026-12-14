/** Returncode convention: preserve raw codes, encode Unix signal termination as -signal. */
export function nativeReturncode(value: unknown): number | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  const { code, signal } = value as { code?: unknown; signal?: unknown };
  if (typeof code === 'number' && Number.isInteger(code) && code >= -2147483648 && code <= 2147483647 && signal == null) return code;
  if (code === null && typeof signal === 'number' && Number.isInteger(signal) && signal >= 1 && signal <= 127) return -signal;
  return undefined;
}

export function nativeOom(value: unknown): {memoryLimitBytes?: number; detail?: string} | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  const {oom_killed, memory_limit_bytes} = value as {oom_killed?: unknown; memory_limit_bytes?: unknown};
  if (oom_killed !== true) return undefined;
  if (typeof memory_limit_bytes !== 'number' || !Number.isSafeInteger(memory_limit_bytes) || memory_limit_bytes <= 0) return {};
  return {memoryLimitBytes: memory_limit_bytes, detail: `cgroup memory limit was ${memory_limit_bytes} bytes`};
}
