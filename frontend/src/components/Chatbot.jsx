import React, { useState, useEffect, useRef } from "react";
import "./Chatbot.css";

const BACKEND_URL = import.meta.env.VITE_BACKEND_URL || "http://localhost:8000";

const DEFAULT_SUGGESTIONS = [
  "What are common early signs of dyslexia?",
  "How can I help my child build reading confidence at home?",
  "Why do children reverse letters like 'b' and 'd'?",
  "What does my child's progress report indicate?",
];

// Clean text formatter that strips markdown artifacts and renders proper HTML
function FormattedMessage({ content }) {
  if (!content) return null;

  // 1. Remove horizontal divider lines (e.g. ---, ___, ===)
  const cleanContent = content
    .replace(/^[ \t]*[-*_]{3,}[ \t]*$/gm, "")
    .trim();

  // 2. Parse inline formatting (bold, italic, code)
  const renderInline = (text) => {
    // Match bold **text** or __text__
    const tokens = text.split(/(\*\*[^*]+\*\*|__[^_]+__)/g);
    return tokens.map((tok, i) => {
      if (
        (tok.startsWith("**") && tok.endsWith("**") && tok.length > 4) ||
        (tok.startsWith("__") && tok.endsWith("__") && tok.length > 4)
      ) {
        return <strong key={i}>{tok.slice(2, -2)}</strong>;
      }
      return tok;
    });
  };

  // 3. Process lines into paragraphs, headers, and bullet lists
  const lines = cleanContent.split("\n");
  const elements = [];
  let currentList = [];

  const flushList = () => {
    if (currentList.length > 0) {
      elements.push(
        <ul key={`ul-${elements.length}`} className="mb-msg-list">
          {currentList.map((item, idx) => (
            <li key={idx}>{renderInline(item)}</li>
          ))}
        </ul>
      );
      currentList = [];
    }
  };

  lines.forEach((rawLine, index) => {
    const line = rawLine.trim();
    if (!line) {
      flushList();
      return;
    }

    // Markdown headers (e.g. ### Header or ## Header)
    const headerMatch = line.match(/^#{1,4}\s+(.+)$/);
    if (headerMatch) {
      flushList();
      elements.push(
        <div key={`h-${index}`} className="mb-msg-heading">
          {renderInline(headerMatch[1])}
        </div>
      );
      return;
    }

    // Bullet points (e.g. - item, * item, • item)
    const bulletMatch = line.match(/^[-*•]\s+(.+)$/);
    if (bulletMatch) {
      currentList.push(bulletMatch[1]);
      return;
    }

    // Numbered items (e.g. 1. item)
    const numberMatch = line.match(/^\d+\.\s+(.+)$/);
    if (numberMatch) {
      currentList.push(numberMatch[1]);
      return;
    }

    // Standard paragraph line
    flushList();
    elements.push(
      <p key={`p-${index}`} className="mb-msg-paragraph">
        {renderInline(line)}
      </p>
    );
  });

  flushList();

  return <div className="mb-msg-formatted">{elements}</div>;
}

export default function Chatbot({ childContext, onClose }) {
  const [messages, setMessages] = useState([
    {
      role: "bot",
      content: `Hello! I'm your MindBloom Dyslexia Assistant. ${
        childContext?.name
          ? `I can help answer questions regarding ${childContext.name}'s progress or dyslexia guidelines.`
          : "Ask me anything about dyslexia, screening insights, or learning strategies!"
      }`,
    },
  ]);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const bottomRef = useRef(null);
  const inputRef = useRef(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, loading]);

  const handleSend = async (queryText) => {
    const text = (queryText || input).trim();
    if (!text || loading) return;

    const userMsg = { role: "user", content: text };
    setMessages((prev) => [...prev, userMsg]);
    setInput("");
    setLoading(true);

    try {
      const resp = await fetch(`${BACKEND_URL}/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          query: text,
          child_context: childContext || null,
        }),
      });

      if (!resp.ok) {
        const errorData = await resp.json().catch(() => ({}));
        throw new Error(errorData.detail || `Server error (${resp.status})`);
      }

      const data = await resp.json();
      const botMsg = {
        role: "bot",
        content: data.answer,
        sources: data.sources || [],
      };
      setMessages((prev) => [...prev, botMsg]);
    } catch (err) {
      console.error("Chatbot request failed:", err);
      setMessages((prev) => [
        ...prev,
        {
          role: "bot",
          content: `I'm having trouble connecting to the dyslexia knowledge server (${err.message || "Connection refused"}). Please verify that the backend server is running on ${BACKEND_URL}.`,
          isError: true,
        },
      ]);
    } finally {
      setLoading(false);
      setTimeout(() => inputRef.current?.focus(), 100);
    }
  };

  const handleKeyDown = (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  return (
    <div className="mb-chatbot-wrapper" role="dialog" aria-label="Dyslexia Support Chatbot">
      {/* Header */}
      <div className="mb-chatbot-header">
        <div className="mb-chatbot-header-info">
          <div className="mb-chatbot-avatar">🌱</div>
          <div>
            <div className="mb-chatbot-title">MindBloom Assistant</div>
            <div className="mb-chatbot-subtitle">Dyslexia Reference & Progress Specialist</div>
          </div>
        </div>
        <div className="mb-chatbot-actions">
          {onClose && (
            <button
              className="mb-chatbot-close-btn"
              onClick={onClose}
              title="Close chat"
              aria-label="Close chat"
            >
              ✕
            </button>
          )}
        </div>
      </div>

      {/* Child Context Pill if available */}
      {childContext?.name && (
        <div className="mb-chatbot-context-banner">
          <span>Active Context: <b>{childContext.name}</b></span>
          {childContext.screeningBand && (
            <span className="mb-context-badge">
              {childContext.screeningBand}
            </span>
          )}
        </div>
      )}

      {/* Messages Scroll Area */}
      <div className="mb-chatbot-messages">
        {messages.map((msg, index) => (
          <div
            key={index}
            className={`mb-chatbot-msg-row ${msg.role === "user" ? "user-row" : "bot-row"}`}
          >
            {msg.role === "bot" && <div className="mb-bot-icon">🧠</div>}
            <div className={`mb-chatbot-bubble ${msg.role} ${msg.isError ? "error" : ""}`}>
              <div className="mb-msg-content">
                {msg.role === "bot" ? (
                  <FormattedMessage content={msg.content} />
                ) : (
                  msg.content
                )}
              </div>

              {/* Source citations */}
              {msg.sources && msg.sources.length > 0 && (
                <div className="mb-sources-box">
                  <span className="mb-sources-title">📚 Handbook References:</span>
                  <div className="mb-sources-tags">
                    {msg.sources.map((s, idx) => (
                      <span key={idx} className="mb-source-tag">
                        📄 {s}
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        ))}

        {loading && (
          <div className="mb-chatbot-msg-row bot-row">
            <div className="mb-bot-icon">🧠</div>
            <div className="mb-chatbot-bubble bot mb-typing-indicator">
              <span></span>
              <span></span>
              <span></span>
            </div>
          </div>
        )}

        <div ref={bottomRef} />
      </div>

      {/* Suggestions (show only when few messages) */}
      {messages.length <= 2 && !loading && (
        <div className="mb-suggestions-container">
          <span className="mb-suggestions-label">Suggested Questions:</span>
          <div className="mb-suggestions-chips">
            {DEFAULT_SUGGESTIONS.map((suggestion, i) => (
              <button
                key={i}
                type="button"
                className="mb-suggestion-chip"
                onClick={() => handleSend(suggestion)}
              >
                {suggestion}
              </button>
            ))}
          </div>
        </div>
      )}

      {/* Input area */}
      <div className="mb-chatbot-input-bar">
        <textarea
          ref={inputRef}
          rows={1}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder="Ask a question about dyslexia or progress…"
          disabled={loading}
        />
        <button
          className="mb-send-btn"
          onClick={() => handleSend()}
          disabled={loading || !input.trim()}
          title="Send message"
        >
          ➤
        </button>
      </div>
    </div>
  );
}
