declare namespace chrome {
  namespace runtime {
    function getURL(path: string): string;
    function sendMessage(message: unknown, callback?: (response: unknown) => void): void;
    const onMessage: {
      addListener(
        callback: (
          message: Record<string, unknown>,
          sender: unknown,
          sendResponse: (response?: unknown) => void
        ) => boolean | void
      ): void;
    };
  }

  namespace storage {
    const local: {
      get(keys: string | string[]): Promise<Record<string, unknown>>;
      set(items: Record<string, unknown>): Promise<void>;
    };
  }

  namespace tabs {
    interface Tab {
      id?: number;
    }
    function query(queryInfo: { url?: string }): Promise<Tab[]>;
    function update(tabId: number, updateProperties: { active?: boolean; url?: string }): Promise<Tab>;
    function create(createProperties: { url: string }): Promise<Tab>;
  }

  namespace windows {
    interface Window {
      id?: number;
    }
    function create(createData: {
      url: string;
      type?: "normal" | "popup" | "panel";
      width?: number;
      height?: number;
    }): Promise<Window>;
  }
}
