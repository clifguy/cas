import { expect, it } from 'vitest';
import type { TraverseRequest } from '../types';

it('types a traversal edge type as one name, as the server does', () => {
  const one: TraverseRequest = { start_id: 'a', edge_type: 'pays' };
  // @ts-expect-error the server accepts one edge type name, not a list
  const many: TraverseRequest = { start_id: 'a', edge_type: ['pays'] };
  expect([one.edge_type, many.edge_type]).toHaveLength(2);
});
