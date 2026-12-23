-- What the gateway said a video costs when it started it (`gateway_cost`, NULL when it did not say), kept with
-- the gateway's id of the video, so that the cost is still known when the server restarts while it is made.
ALTER TABLE job ADD COLUMN gateway_cost numeric CHECK (gateway_cost >= 0);
