import { TOPICS } from "./topics";

export interface Topic {
  kind: string;
  title: string;
  subject: string;
  why: string;
  bad: string;
  good: string;
}

/** The topic of a kind, or of its nearest parent, or a general one. Mirrors explain.topic_for. */
export function topicFor(kind: string): Topic {
  for (let name = kind; name; name = name.slice(0, Math.max(0, name.lastIndexOf(".")))) {
    if (Object.hasOwn(TOPICS, name)) return TOPICS[name];
  }
  return {
    kind,
    title: `result of unspecified order (${kind})`,
    subject: "the items of this result",
    why: "The source does not promise the order of its results. Sort them, or do not depend on the order.",
    bad: "items = list(source)",
    good: "items = sorted(source)",
  };
}
