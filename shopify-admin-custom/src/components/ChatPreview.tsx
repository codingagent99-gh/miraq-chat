/** A drawing of the chat on a store, for the setup page. Not a working chat. */
export default function ChatPreview() {
  return (
    <div className="mq-card mq-preview" role="img" aria-label="Example of the chat on a store">
      <div className="mq-preview-bar">
        <span>Your store</span>
        <i />
        <i />
      </div>
      <div className="mq-preview-page">
        <div className="mq-preview-hero" />
        <div className="mq-preview-grid">
          {[0, 1, 2, 3, 4, 5].map((n) => (
            <div key={n} />
          ))}
        </div>
        <div className="mq-preview-hero" />
        <div className="mq-preview-chat">
          <div className="mq-preview-head">MiraQ</div>
          <div className="mq-preview-body">
            <p className="mq-preview-me">Do you have this in black?</p>
            <p>Yes, both of these are in stock.</p>
            <div className="mq-preview-products">
              <div>
                <span style={{ background: "linear-gradient(135deg, #3b3d42, #1d1e21)" }} />
                <b>Matte black</b>
                <small>$24.00</small>
              </div>
              <div>
                <span style={{ background: "linear-gradient(135deg, #5a5d66, #2f3138)" }} />
                <b>Graphite</b>
                <small>$26.00</small>
              </div>
            </div>
            <p className="mq-preview-me">What is your return policy?</p>
            <p>You can return unused items within 30 days.</p>
          </div>
          <div className="mq-preview-input">Ask a question</div>
        </div>
      </div>
    </div>
  );
}
