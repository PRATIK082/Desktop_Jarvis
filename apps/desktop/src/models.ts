// Audio/omni/vision and embedding models cannot hold a conversation: they
// answer with a bare verdict word or a planning trace instead of a reply.
// Mirrors is_chat_capable_model in the sidecar so the UI never offers one.
const NON_CHAT_MODEL = /embed|bge-|nomic|e5-|audio|omni|vl-|-vl/i;

export function isChatCapableModel(name: string): boolean {
  return !NON_CHAT_MODEL.test(name);
}
