// "How to call plays" — the teaching examples (Item 3). ONE source for the setup-flow section,
// the game-screen panel, and the test. Every `say` phrase below is verified to parse under the
// FROZEN production grammar (voiceGrammar.parseVoice) to the `want` structure; the Item 3 test
// re-parses each one so the teaching can never drift from what the parser actually accepts.
//
// They teach the Item 1 model: tap the mic, say the whole play in one breath, tap to stop.

export const HOWTO_TITLE = 'How to call plays'

export const HOWTO_INTRO = [
  'Tap the mic, say the whole play, then tap the mic again to stop — no rush.',
  'The mic stays open for the whole call; the chip then shows the full read so you can fix any piece before it logs.',
]

export type CallExample = {
  type: string              // the play type this teaches (heading)
  say: string               // say this in one breath
  teaches: string           // what it logs, in plain words
  offSets?: string[]        // team offensive-set names this phrase needs (none needed here)
  want: { action: Record<string, any> | null; extra?: Record<string, any> }
}

export const CALL_EXAMPLES: CallExample[] = [
  {
    type: 'Made shot (with the spot)',
    say: 'number 10 made a three from the right wing',
    teaches: 'A made 3 for #10 from the right wing.',
    want: { action: { kind: 'made', pts: 3 }, extra: { spot: 'right_wing', jersey: '10' } },
  },
  {
    type: 'Missed shot, then the rebound',
    say: 'number 7 missed the layup, defensive rebound by 5',
    teaches: 'Logs the defensive rebound off #7’s miss.',
    want: { action: { kind: 'reb', off: false }, extra: { jersey: '7' } },
  },
  {
    type: 'Forced turnover (by type)',
    say: 'defense forces the turnover, bad pass',
    teaches: 'A turnover, typed as a bad pass.',
    want: { action: { kind: 'turnover' }, extra: { turnover_type: 'bad_pass' } },
  },
  {
    type: 'Foul',
    say: 'shooting foul on number 12',
    teaches: 'A shooting foul on #12.',
    want: { action: { kind: 'foul', foulType: 'shooting', shotValue: 2, player: '12' } },
  },
  {
    type: 'Set call',
    say: 'they are in a two three zone',
    teaches: 'Tags this possession’s defense as a 2-3 zone — no play logged.',
    want: { action: null, extra: { def_set: '2-3 Zone' } },
  },
  {
    type: 'Free-throw trip',
    say: 'number 4 free throw good',
    teaches: 'A made free throw for #4.',
    want: { action: { kind: 'ft', made: true }, extra: { jersey: '4' } },
  },
]
