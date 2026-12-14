export const MAX_SESSION_MEMORY_MB = 6144;
export const SESSION_MEMORY_CAPABILITY = 'session-memory:v1';

export function validSessionMemoryMb(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 1 && value <= MAX_SESSION_MEMORY_MB;
}

export function defaultSessionMemoryMb(project: string, purpose: string): number | undefined {
  if (project.toLowerCase() === 'datatalksclub/website' && (purpose === 'implement' || purpose === 'fix')) {
    return 6144;
  }
  return undefined;
}
