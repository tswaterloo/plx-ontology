export function ReaderRecordTitle({ title }: { title: string }) {
  // The existing record title separates its identifier and name with a middle dot.
  const [identity, ...name] = title.split(" · ");
  return name.length && identity ? <>{identity}{" "}<span className="reader-record-name">{name.join(" · ")}</span></> : title;
}
