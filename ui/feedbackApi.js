import { raw } from './api.js';

const ticketPath = id => '/feedback/' + encodeURIComponent(id);
const chunkPath = source => '/knowledge-bases/' + encodeURIComponent(source.kb_id)
  + '/documents/' + encodeURIComponent(source.doc_id) + '/chunks/' + encodeURIComponent(source.chunk_id);

export const feedbackApi = {
  listing: (status, page, size) => raw('/feedback?' + new URLSearchParams({ status, page, page_size: size })),
  ticket: id => raw(ticketPath(id)),
  update: (id, body) => raw(ticketPath(id), 'PUT', body),
  deleteTickets: ticketIds => raw('/feedback', 'DELETE', { ticket_ids: ticketIds }),
  get: source => raw(chunkPath(source)),
  save: (source, body) => raw(chunkPath(source), 'PUT', body),
};
