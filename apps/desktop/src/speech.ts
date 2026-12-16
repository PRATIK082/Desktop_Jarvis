// Text preparation for the speech synthesizer.
//
// Replies arrive as one long string, and the synthesizer hangs on very long
// utterances. It also only reports onend between utterances, so a single
// 60-second news reply gives the stall watchdog no progress to observe and
// looks identical to a hung queue. Splitting into sentences keeps every chunk
// short and gives the watchdog a heartbeat.
export function splitForSpeech(text: string): string[] {
  return (text.match(/[^.!?\n]+[.!?]*/g) ?? [])
    .map((sentence) => sentence.trim())
    .filter((sentence) => sentence.length > 0);
}
