/** These references return one row from a prior query after a new access check. */
export function isSavedRowHandle(handle: string) {
  return handle.startsWith("sql://") && handle.includes("#saved=");
}
