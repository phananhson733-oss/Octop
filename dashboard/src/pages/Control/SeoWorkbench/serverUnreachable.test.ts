import { describe, expect, it } from "vitest";
import { ApiResponseError } from "../../../api/responseError";
import { isServerUnreachable } from "./serverUnreachable";

describe("isServerUnreachable", () => {
  it("treats a proxy 502 and a failed fetch as the server being away", () => {
    expect(
      isServerUnreachable(
        new Error(
          'Request failed: 502 Bad Gateway - {"status":"error","code":502,"message":"Application failed to respond","request_id":"r1"}',
        ),
      ),
    ).toBe(true);
    expect(
      isServerUnreachable(new Error("Request failed: 504 Gateway Timeout")),
    ).toBe(true);
    expect(isServerUnreachable(new TypeError("Failed to fetch"))).toBe(true);
  });

  it("keeps errors that Octop itself answered", () => {
    expect(
      isServerUnreachable(
        new Error(
          'Request failed: 503 Service Unavailable - {"error":{"code":"BRIDGE_NOT_CONNECTED","message":"Bridge offline"}}',
        ),
      ),
    ).toBe(false);
    expect(
      isServerUnreachable(
        new Error(
          'Request failed: 500 Internal Server Error - {"error":{"code":"INTERNAL","message":"boom"}}',
        ),
      ),
    ).toBe(false);
    expect(isServerUnreachable("Request failed: 502")).toBe(false);
  });

  it("reads the status of an API response error", () => {
    // A proxy's own error page has a message but no Octop error code.
    expect(
      isServerUnreachable(
        new ApiResponseError(
          502,
          { message: "Application failed to respond" },
          "r1",
        ),
      ),
    ).toBe(true);
    expect(isServerUnreachable(new ApiResponseError(504, null, null))).toBe(
      true,
    );
    expect(
      isServerUnreachable(
        new ApiResponseError(
          503,
          { code: "BRIDGE_NOT_CONNECTED", message: "Bridge offline" },
          null,
        ),
      ),
    ).toBe(false);
    expect(
      isServerUnreachable(
        new ApiResponseError(500, { code: "INTERNAL", message: "boom" }, null),
      ),
    ).toBe(false);
  });
});
